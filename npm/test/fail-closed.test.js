// #71: TaxPreFlight.audit fails closed, and the classification prong follows
// the Python contract (a supported action, boolean facts, ambiguous facts
// block, closed claim vocabulary). Also the non-ASCII state fold in
// NexusGuard.
const assert = require('node:assert/strict');
const { test } = require('node:test');
const { TaxPreFlight, ClassificationGuard, NexusGuard, WorkerType, canonicalWorkerType } = require('../dist/index.js');

const EMPLOYEE_FACTS = { provides_tools: true, reimburses_expenses: true, indefinite_relationship: true };
const CONTRACTOR_FACTS = { provides_tools: false, reimburses_expenses: false, indefinite_relationship: false };
const NEXUS_FIELDS = { state: 'CA', sales_data: { amount: 100, transactions: 0 }, claimed_collects_tax: false };
const HIRE_OK = { action: 'hire', worker_type: 'W2', worker_facts: EMPLOYEE_FACTS };
const NEXUS_OK = { action: 'economic_nexus', ...NEXUS_FIELDS };
// Every property name of Object.prototype (constructor, toString,
// hasOwnProperty, the __proto__ accessor, ...), so no prototype key can be
// read as a claim, an action or a state.
const PROTOTYPE_KEYS = Object.getOwnPropertyNames(Object.prototype);

const blocked = (intent, pattern) => {
    const result = TaxPreFlight.audit(intent);
    assert.equal(result.allowed, false);
    if (pattern) {
        assert.match(result.blocks.join(' | '), pattern);
    }
    return result;
};

test('the passing fixtures pass', () => {
    assert.deepEqual(TaxPreFlight.audit(HIRE_OK), { allowed: true, blocks: [], checks_run: ['worker_classification'] });
    assert.deepEqual(TaxPreFlight.audit(NEXUS_OK), { allowed: true, blocks: [], checks_run: ['economic_nexus'] });
});

// --- Intake -----------------------------------------------------------------

for (const intent of [null, undefined, 'raw-response-text', '', 0, 42, true, false, [], [EMPLOYEE_FACTS], () => ({})]) {
    test(`blocks a non-object intent without throwing (${typeof intent} ${JSON.stringify(intent)})`, () => {
        const result = blocked(intent, /Intent must be an object/);
        assert.deepEqual(result.checks_run, []);
    });
}

test('blocks an empty intent', () => {
    const result = blocked({}, /Missing or unsupported action/);
    assert.deepEqual(result.checks_run, []);
});

test('blocks an intent without an action even when its fields would pass', () => {
    blocked({ worker_type: 'W2', worker_facts: EMPLOYEE_FACTS }, /Missing or unsupported action/);
    blocked({ ...NEXUS_FIELDS }, /Missing or unsupported action/);
    blocked({ worker_type: 'W2', worker_facts: EMPLOYEE_FACTS, ...NEXUS_FIELDS }, /Missing or unsupported action/);
    blocked({ amount: 5000, vendor: 'ACME', service_type: 'professional_fees' }, /Missing or unsupported action/);
});

test('ignores inherited fields: they do not satisfy a check', () => {
    blocked(Object.create(HIRE_OK), /Missing or unsupported action/);
    blocked(Object.assign(Object.create({ worker_type: 'W2', worker_facts: EMPLOYEE_FACTS }), { action: 'hire' }), /worker_facts must be an object/);
});

test('blocks an intent whose fields cannot be read', () => {
    // The getter is defined last: spreading the intent would run it. Each
    // intent carries only its own action's fields, so one check runs.
    const throwing = (key, base = HIRE_OK) => {
        const intent = { ...base };
        Object.defineProperty(intent, key, { enumerable: true, get() { throw new Error('boom'); } });
        return intent;
    };
    // Before a check is chosen (the action itself), checks_run is empty;
    // after, it names the check that started, which blocked.
    assert.deepEqual(blocked(throwing('action'), /could not be read/).checks_run, []);
    for (const key of ['worker_type', 'worker_facts']) {
        assert.deepEqual(blocked(throwing(key), /could not be read/).checks_run, ['worker_classification']);
    }
    for (const key of ['state', 'sales_data', 'claimed_collects_tax']) {
        assert.deepEqual(blocked(throwing(key, NEXUS_OK), /could not be read/).checks_run, ['economic_nexus']);
    }

    for (const name of ['provides_tools', 'reimburses_expenses', 'indefinite_relationship']) {
        const facts = { ...EMPLOYEE_FACTS };
        Object.defineProperty(facts, name, { enumerable: true, get() { throw new Error('boom'); } });
        const result = blocked({ action: 'hire', worker_type: 'W2', worker_facts: facts }, /could not be read/);
        assert.deepEqual(result.checks_run, ['worker_classification']);
    }

    for (const key of ['amount', 'transactions']) {
        const sales = { amount: 100, transactions: 0 };
        Object.defineProperty(sales, key, { enumerable: true, get() { throw new Error('boom'); } });
        assert.deepEqual(blocked({ ...NEXUS_OK, sales_data: sales }, /could not be read/).checks_run, ['economic_nexus']);
    }

    // A field of the second check that cannot be read blocks too, and both
    // checks are listed.
    assert.deepEqual(blocked(throwing('worker_facts', NEXUS_OK), /could not be read/).checks_run, ['economic_nexus', 'worker_classification']);
    assert.deepEqual(blocked(throwing('sales_data', HIRE_OK), /could not be read/).checks_run, ['worker_classification', 'economic_nexus']);

    const trap = () => { throw new Error('boom'); };
    for (const handler of [{ getOwnPropertyDescriptor: trap }, { get: trap }, { has: trap, getOwnPropertyDescriptor: trap, get: trap }]) {
        assert.deepEqual(blocked(new Proxy({ ...HIRE_OK }, handler), /could not be read/).checks_run, []);
    }
    // A proxy that lets the action through and throws on a later field.
    const lateTrap = new Proxy({ ...HIRE_OK }, { get(target, key) { if (key === 'worker_facts') { throw new Error('boom'); } return target[key]; } });
    assert.deepEqual(blocked(lateTrap, /could not be read/).checks_run, ['worker_classification']);
    // A proxy whose descriptor trap throws for the other check's fields:
    // they may hold a claim, so that check runs too and blocks as
    // unreadable (Devin, cubic on #107).
    const lookupTrap = new Proxy({ ...NEXUS_OK }, {
        getOwnPropertyDescriptor(target, key) {
            if (key === 'worker_type' || key === 'worker_facts') { throw new Error('boom'); }
            return Reflect.getOwnPropertyDescriptor(target, key);
        },
    });
    assert.deepEqual(TaxPreFlight.audit(lookupTrap), { allowed: false, blocks: ['The intent could not be read.'], checks_run: ['economic_nexus', 'worker_classification'] });
    // One the audit reads for neither check (state on a hire intent) still blocks.
    const stateTrap = new Proxy({ ...HIRE_OK }, {
        getOwnPropertyDescriptor(target, key) {
            if (key === 'state') { throw new Error('boom'); }
            return Reflect.getOwnPropertyDescriptor(target, key);
        },
    });
    assert.deepEqual(TaxPreFlight.audit(stateTrap), { allowed: false, blocks: ['The intent could not be read.'], checks_run: ['worker_classification'] });
});

test('an unreadable field in one check does not stop the other check', () => {
    // CodeRabbit on #107: the nexus block must still be reported.
    const intent = { ...HIRE_OK, state: 'NY', sales_data: { amount: 600000, transactions: 0 }, claimed_collects_tax: false };
    Object.defineProperty(intent, 'worker_facts', { enumerable: true, get() { throw new Error('boom'); } });
    const result = blocked(intent);
    assert.deepEqual(result.checks_run, ['worker_classification', 'economic_nexus']);
    assert.equal(result.blocks[0], 'The intent could not be read.');
    assert.match(result.blocks[1], /Nexus threshold exceeded in NY/);
    assert.equal(result.blocks.length, 2);

    // Both checks unreadable: the reason is given once.
    const both = { action: 'hire', state: 'NY', claimed_collects_tax: false };
    for (const key of ['worker_facts', 'sales_data']) {
        Object.defineProperty(both, key, { enumerable: true, get() { throw new Error('boom'); } });
    }
    assert.deepEqual(TaxPreFlight.audit(both), { allowed: false, blocks: ['The intent could not be read.'], checks_run: ['worker_classification', 'economic_nexus'] });
});

// --- Action -----------------------------------------------------------------

for (const action of ['hire', 'HIRE', ' hire ', 'Hire', 'hire\n', '\thire', 'hire_worker', 'hire worker', 'Hire Worker', 'worker_classification']) {
    test(`accepts the hire action spelled ${JSON.stringify(action)}`, () => {
        const result = TaxPreFlight.audit({ ...HIRE_OK, action });
        assert.equal(result.allowed, true);
        assert.deepEqual(result.checks_run, ['worker_classification']);
    });
}

for (const action of ['economic_nexus', 'Economic Nexus', 'ECONOMIC_NEXUS', 'sales_tax_check', 'sales tax assessment']) {
    test(`accepts the nexus action spelled ${JSON.stringify(action)}`, () => {
        const result = TaxPreFlight.audit({ ...NEXUS_OK, action });
        assert.equal(result.allowed, true);
        assert.deepEqual(result.checks_run, ['economic_nexus']);
    });
}

const UNSUPPORTED_ACTIONS = [
    'pay_invoice', 'corporate_action', 'trade_tax', 'fire', 'hires', 'hired', 'hiring', 'hire-worker',
    'economic__nexus', 'economic-nexus', 'hirehire', '', ' ', null, undefined, 42, true, {}, ['hire'],
    'hire\u200b', '\u200bhire', 'h\u0456re', '\uff48\uff49\uff52\uff45', 'hire\u00a0', '\u2003hire', 'HIRE\u0130',
    'hire\u2028', 'hire\u2029', '\u2028hire', 'hire\u0085', ' '.repeat(300) + 'hire', ...PROTOTYPE_KEYS,
];
for (const action of UNSUPPORTED_ACTIONS) {
    const label = typeof action === 'string' && action.length > 40 ? `${action.length} chars` : JSON.stringify(action);
    test(`blocks the action ${label}`, () => {
        const result = blocked({ ...HIRE_OK, ...NEXUS_FIELDS, action }, /Missing or unsupported action/);
        assert.deepEqual(result.checks_run, []);
    });
}

// #71: a claim in the intent is never ignored. The action's check runs
// first; the other check runs too when its own fields are present, as in
// the Python SDK (#108). A field set to null, undefined or "" is present
// here; Python treats None and "" as absent, so this SDK is stricter there.
test('a check whose fields are present runs after the action check', () => {
    const hire = blocked({ action: 'hire', ...NEXUS_FIELDS }, /worker_facts must be an object/);
    assert.deepEqual(hire.checks_run, ['worker_classification', 'economic_nexus']);
    assert.equal(hire.blocks.length, 1);

    const mismatch = blocked({ ...NEXUS_OK, worker_type: '1099', worker_facts: EMPLOYEE_FACTS }, /Misclassification Risk: Logic says W2, Intent says 1099/);
    assert.deepEqual(mismatch.checks_run, ['economic_nexus', 'worker_classification']);

    assert.deepEqual(
        TaxPreFlight.audit({ ...NEXUS_OK, worker_type: 'W-2', worker_facts: EMPLOYEE_FACTS }),
        { allowed: true, blocks: [], checks_run: ['economic_nexus', 'worker_classification'] },
    );
    assert.deepEqual(
        TaxPreFlight.audit({ ...HIRE_OK, ...NEXUS_FIELDS }),
        { allowed: true, blocks: [], checks_run: ['worker_classification', 'economic_nexus'] },
    );

    // Both checks block: both reasons are reported, the action's first.
    const both = blocked({ ...HIRE_OK, worker_type: '1099', state: 'NY', sales_data: { amount: 600000, transactions: 0 }, claimed_collects_tax: false });
    assert.equal(both.blocks.length, 2);
    assert.match(both.blocks[0], /Misclassification Risk/);
    assert.match(both.blocks[1], /Nexus threshold exceeded in NY/);
});

for (const key of ['worker_type', 'worker_facts']) {
    for (const value of [null, undefined, '', false, 0, {}, 'W2']) {
        test(`a nexus intent with ${key} ${JSON.stringify(value)} also runs classification`, () => {
            const result = blocked({ ...NEXUS_OK, [key]: value });
            assert.deepEqual(result.checks_run, ['economic_nexus', 'worker_classification']);
        });
    }
}

for (const key of ['sales_data', 'claimed_collects_tax', 'tax_decision']) {
    for (const value of [null, undefined, '', false, 'no_tax']) {
        test(`a hire intent with ${key} ${JSON.stringify(value)} also runs nexus`, () => {
            const result = blocked({ ...HIRE_OK, [key]: value });
            assert.deepEqual(result.checks_run, ['worker_classification', 'economic_nexus']);
        });
    }
}

test('field names are exact: a misspelled key is an unknown field', () => {
    for (const key of ['workerType', 'Worker_Type', 'worker-type', 'worker_type ', 'WORKER_FACTS']) {
        assert.deepEqual(TaxPreFlight.audit({ ...NEXUS_OK, [key]: '1099' }).checks_run, ['economic_nexus']);
        blocked({ action: 'hire', [key]: 'W2', worker_facts: EMPLOYEE_FACTS }, /worker_type must be one of|worker_facts must be an object/);
    }
});

test('state alone does not start the nexus check on a hire intent', () => {
    assert.deepEqual(TaxPreFlight.audit({ ...HIRE_OK, state: 'NY' }), { allowed: true, blocks: [], checks_run: ['worker_classification'] });
});

test('inherited fields do not start the other check', () => {
    const intent = Object.assign(Object.create({ worker_type: '1099', worker_facts: EMPLOYEE_FACTS }), NEXUS_OK);
    assert.deepEqual(TaxPreFlight.audit(intent), { allowed: true, blocks: [], checks_run: ['economic_nexus'] });
    const hire = Object.assign(Object.create({ sales_data: { amount: 600000, transactions: 0 }, claimed_collects_tax: false }), HIRE_OK);
    assert.deepEqual(TaxPreFlight.audit(hire), { allowed: true, blocks: [], checks_run: ['worker_classification'] });
});

test('a getter on the first check cannot remove the other check before it is found', () => {
    // cubic on #107: the worker_type getter deletes the nexus claim, but the
    // nexus check was already chosen, so it runs on what is left and blocks.
    const intent = { action: 'hire', worker_facts: EMPLOYEE_FACTS, state: 'NY', sales_data: { amount: 600000, transactions: 0 }, claimed_collects_tax: false };
    Object.defineProperty(intent, 'worker_type', {
        enumerable: true,
        configurable: true,
        get() { delete intent.sales_data; delete intent.claimed_collects_tax; return 'W2'; },
    });
    const result = blocked(intent, /sales_data must be an object/);
    assert.deepEqual(result.checks_run, ['worker_classification', 'economic_nexus']);

    const nexus = { ...NEXUS_OK, worker_facts: EMPLOYEE_FACTS };
    Object.defineProperty(nexus, 'state', {
        enumerable: true,
        get() { delete nexus.worker_type; delete nexus.worker_facts; return 'CA'; },
    });
    Object.defineProperty(nexus, 'worker_type', { enumerable: true, configurable: true, writable: true, value: '1099' });
    const second = blocked(nexus, /worker_facts must be an object/);
    assert.deepEqual(second.checks_run, ['economic_nexus', 'worker_classification']);
});

test('looking for the other check does not read its fields twice', () => {
    const reads = { worker_type: 0, worker_facts: 0 };
    const intent = { ...NEXUS_OK };
    Object.defineProperty(intent, 'worker_type', { enumerable: true, get() { reads.worker_type += 1; return reads.worker_type === 1 ? 'W2' : '1099'; } });
    Object.defineProperty(intent, 'worker_facts', { enumerable: true, get() { reads.worker_facts += 1; return reads.worker_facts === 1 ? EMPLOYEE_FACTS : CONTRACTOR_FACTS; } });
    assert.deepEqual(TaxPreFlight.audit(intent), { allowed: true, blocks: [], checks_run: ['economic_nexus', 'worker_classification'] });
    assert.deepEqual(reads, { worker_type: 1, worker_facts: 1 });
});

// --- Classification ---------------------------------------------------------

// The Python guard's table, for every combination of the three facts.
const DECISIONS = [
    [[true, true, true], 'W2'],
    [[true, true, false], 'W2'],
    [[true, false, true], 'W2'],
    [[true, false, false], null],
    [[false, true, true], null],
    [[false, true, false], null],
    [[false, false, true], null],
    [[false, false, false], '1099'],
];

for (const [[tools, expenses, indefinite], expected] of DECISIONS) {
    const facts = { provides_tools: tools, reimburses_expenses: expenses, indefinite_relationship: indefinite };
    test(`verifyWorkerStatus(${tools}, ${expenses}, ${indefinite}) is ${expected}`, () => {
        assert.equal(ClassificationGuard.verifyWorkerStatus(tools, expenses, indefinite), expected);
    });
    for (const claim of ['W2', '1099']) {
        test(`audit of ${JSON.stringify(facts)} claimed ${claim}`, () => {
            const result = TaxPreFlight.audit({ action: 'hire', worker_type: claim, worker_facts: facts });
            if (expected === null) {
                assert.equal(result.allowed, false);
                assert.match(result.blocks[0], /ambiguous/);
            } else if (expected === claim) {
                assert.equal(result.allowed, true);
            } else {
                assert.equal(result.allowed, false);
                assert.equal(result.blocks[0], `Misclassification Risk: Logic says ${expected}, Intent says ${claim}`);
            }
        });
    }
}

test('verifyWorkerStatus returns null for a non-boolean fact', () => {
    for (const bad of ['true', 1, 0, null, undefined, {}, []]) {
        assert.equal(ClassificationGuard.verifyWorkerStatus(bad, true, true), null);
        assert.equal(ClassificationGuard.verifyWorkerStatus(true, bad, true), null);
        assert.equal(ClassificationGuard.verifyWorkerStatus(true, true, bad), null);
    }
});

for (const worker_facts of [null, undefined, 'yes', 1, true, [], [true, true, true]]) {
    test(`blocks worker_facts ${JSON.stringify(worker_facts)}`, () => {
        blocked({ action: 'hire', worker_type: 'W2', worker_facts }, /worker_facts must be an object/);
    });
}

for (const bad of ['true', 'false', 'no', 1, 0, null, undefined, {}, []]) {
    test(`blocks a worker fact given as ${JSON.stringify(bad)}`, () => {
        for (const name of ['provides_tools', 'reimburses_expenses', 'indefinite_relationship']) {
            blocked({ action: 'hire', worker_type: '1099', worker_facts: { ...CONTRACTOR_FACTS, [name]: bad } }, new RegExp(`worker_facts\\.${name} must be a boolean`));
        }
    });
}

test('blocks a missing worker fact', () => {
    for (const name of ['provides_tools', 'reimburses_expenses', 'indefinite_relationship']) {
        const facts = { ...CONTRACTOR_FACTS };
        delete facts[name];
        blocked({ action: 'hire', worker_type: '1099', worker_facts: facts }, /must be a boolean/);
    }
});

test('a hire intent with only a claim, or only facts, blocks', () => {
    const result = blocked({ action: 'hire', worker_type: '1099' }, /worker_facts must be an object/);
    assert.deepEqual(result.checks_run, ['worker_classification']);
    blocked({ action: 'hire', worker_facts: EMPLOYEE_FACTS }, /worker_type must be one of/);
    blocked({ action: 'hire', worker_facts: CONTRACTOR_FACTS }, /worker_type must be one of/);
});

const VALID_CLAIMS = [
    ['W2', 'W2'], ['w2', 'W2'], ['W-2', 'W2'], ['w_2', 'W2'], ['W 2', 'W2'], ['W--2', 'W2'],
    ['employee', 'W2'], ['EMPLOYEE', 'W2'], ['Employee', 'W2'],
    ['1099', '1099'], ['1099-NEC', '1099'], ['1099_nec', '1099'], ['1099 nec', '1099'], ['1099NEC', '1099'],
    ['contractor', '1099'], ['Independent Contractor', '1099'], ['independent-contractor', '1099'],
    ['independent_contractor', '1099'], ['independentcontractor', '1099'], ['Independent  Contractor', '1099'],
    [' W2 ', 'W2'], ['W2\t', 'W2'], ['\nW2', 'W2'], ['\r\n1099\r\n', '1099'],
    // Separators are dropped wherever they are, as in Python.
    ['-W2', 'W2'], ['W2-', 'W2'], ['_1099_', '1099'],
];
for (const [claim, canonical] of VALID_CLAIMS) {
    test(`reads the claim ${JSON.stringify(claim)} as ${canonical}`, () => {
        assert.equal(canonicalWorkerType(claim), canonical);
        const facts = canonical === 'W2' ? EMPLOYEE_FACTS : CONTRACTOR_FACTS;
        assert.equal(TaxPreFlight.audit({ action: 'hire', worker_type: claim, worker_facts: facts }).allowed, true);
    });
}

const INVALID_CLAIMS = [
    '', ' ', 'W', '2', 'W22', 'W2W2', 'W2s', 'employees', 'contractors', 'non-employee', '1099 contractor',
    'contractor, not W-2', 'W.2', 'W/2', 'W2!', 'W2.', 'W\u200b2', 'W2\u200b', '\ufeffW2', 'W2\u00a0', '\u2003W2',
    'W2\u2028', 'W2\u0085', '\u0415MPLOYEE', '\u0395MPLOYEE', '\uff37\uff12', 'W\uff12', '\uff11099', 'W\u03322',
    'W' + '2'.repeat(100000), ' '.repeat(300) + 'W2', 'W2' + '\t'.repeat(60000) + '!',
    0, 2, 1099, null, undefined, false, true, {}, ['W2'], ...PROTOTYPE_KEYS,
];
for (const claim of INVALID_CLAIMS) {
    const label = typeof claim === 'string' && claim.length > 40 ? `${JSON.stringify(claim.slice(0, 6))}... (${claim.length} chars)` : JSON.stringify(claim);
    test(`refuses the claim ${label}`, () => {
        assert.equal(canonicalWorkerType(claim), null);
        blocked({ action: 'hire', worker_type: claim, worker_facts: EMPLOYEE_FACTS }, /worker_type must be one of/);
        blocked({ action: 'hire', worker_type: claim, worker_facts: CONTRACTOR_FACTS }, /worker_type must be one of/);
    });
}

test('a long run of whitespace inside a claim is refused in linear time', () => {
    // A regex that trims both ends backtracks over the run (CodeQL, #107).
    const claim = 'W2' + '\t'.repeat(200) + '!';
    const started = process.hrtime.bigint();
    for (let i = 0; i < 1000; i += 1) {
        assert.equal(canonicalWorkerType(claim), null);
    }
    const elapsedMs = Number(process.hrtime.bigint() - started) / 1e6;
    assert.ok(elapsedMs < 1000, `1000 claims took ${elapsedMs} ms`);
});

test('reads the claim and every fact once', () => {
    const reads = { worker_type: 0, provides_tools: 0, reimburses_expenses: 0, indefinite_relationship: 0 };
    const facts = {};
    for (const name of ['provides_tools', 'reimburses_expenses', 'indefinite_relationship']) {
        // true on the first read, a non-boolean afterwards
        Object.defineProperty(facts, name, { enumerable: true, get() { reads[name] += 1; return reads[name] === 1 ? true : 'later'; } });
    }
    const intent = { action: 'hire', worker_facts: facts };
    Object.defineProperty(intent, 'worker_type', { enumerable: true, get() { reads.worker_type += 1; return reads.worker_type === 1 ? 'W2' : '1099'; } });

    const result = TaxPreFlight.audit(intent);
    assert.deepEqual(reads, { worker_type: 1, provides_tools: 1, reimburses_expenses: 1, indefinite_relationship: 1 });
    assert.equal(result.allowed, true);
});

// --- Nexus ------------------------------------------------------------------

test('blocks a nexus intent without a transaction count', () => {
    blocked({ action: 'economic_nexus', state: 'NY', sales_data: { amount: 100 }, claimed_collects_tax: false }, /sales_data\.transactions is required/);
    blocked({ action: 'economic_nexus', state: 'CA', sales_data: { amount: 100 }, claimed_collects_tax: false }, /sales_data\.transactions is required/);
    blocked({ action: 'economic_nexus', state: 'NY', sales_data: { amount: 100, transactions: undefined }, claimed_collects_tax: false }, /finite numeric value/);
});

test('blocks a nexus intent without sales_data', () => {
    blocked({ action: 'economic_nexus', state: 'NY', claimed_collects_tax: false }, /sales_data must be an object/);
});

test('blocks the NY count prong it can no longer skip', () => {
    blocked({ action: 'economic_nexus', state: 'NY', sales_data: { amount: 100, transactions: 150 }, claimed_collects_tax: false }, /Nexus threshold exceeded in NY/);
});

test('checkNexus requires the count only for a state with a count prong', () => {
    assert.match(NexusGuard.checkNexus('NY', 100, undefined, false).error, /transactions is required for NY/);
    assert.deepEqual(NexusGuard.checkNexus('CA', 100, undefined, false), { verified: true });
    assert.deepEqual(NexusGuard.checkNexus('FL', 200000, undefined, true), { verified: true });
});

const NOT_A_STATE = ['\ufb02', '\u0131l', '\u0131L', 'F\u200bL', '\uff26\uff2c', '\u0421\u0410', 'C\u0410', ' CA', 'CA ', 'C A', 'CAL', ...PROTOTYPE_KEYS];
for (const state of NOT_A_STATE) {
    test(`does not read the state ${JSON.stringify(state)} as a configured state`, () => {
        assert.match(NexusGuard.checkNexus(state, 200000, 0, true).error, /not in configured nexus threshold table/);
        blocked({ action: 'economic_nexus', state, sales_data: { amount: 200000, transactions: 0 }, claimed_collects_tax: true }, /not in configured nexus threshold table/);
    });
}

test('ASCII state codes are still case-insensitive', () => {
    for (const state of ['fl', 'Fl', 'FL', 'ny', 'Ca', 'tX']) {
        const result = NexusGuard.checkNexus(state, 200000, 0, true);
        assert.equal(result.verified, NexusGuard.checkNexus(state.toUpperCase(), 200000, 0, true).verified);
        assert.doesNotMatch(result.error || '', /not in configured/);
    }
});

// Devin and cubic on #107: tax_decision is read and checked whenever it is
// present, so a legacy claim the audit does not verify cannot ride along.
const u = (code) => String.fromCharCode(code);

test('tax_decision "no_tax" that agrees with claimed_collects_tax false passes', () => {
    assert.deepEqual(
        TaxPreFlight.audit({ ...NEXUS_OK, claimed_collects_tax: false, tax_decision: 'no_tax' }),
        { allowed: true, blocks: [], checks_run: ['economic_nexus'] },
    );
});

test('tax_decision "no_tax" that contradicts claimed_collects_tax true blocks', () => {
    const result = blocked({
        action: 'economic_nexus', state: 'NY', sales_data: { amount: 600000, transactions: 0 },
        claimed_collects_tax: true, tax_decision: 'no_tax',
    }, /contradicts claimed_collects_tax: true/);
    assert.deepEqual(result.checks_run, ['economic_nexus']);
});

const NOT_NO_TAX = [
    'collect_tax', 'tax', 'yes', 'NO_TAX', 'No_Tax', 'no-tax', 'no tax', 'notax', 'no__tax', 'no_taxes',
    ' no_tax', 'no_tax ', 'no_tax\n', '\tno_tax', '', null, undefined, false, true, 0, {}, [], ['no_tax'],
    'no' + u(0x200b) + '_tax', 'n' + u(0x043e) + '_tax', u(0xff4e) + 'o_tax', 'no' + u(0xff3f) + 'tax',
    'no_tax' + u(0x2028), u(0xfeff) + 'no_tax',
];
for (const value of NOT_NO_TAX) {
    test(`blocks tax_decision ${JSON.stringify(value)}, with or without claimed_collects_tax`, () => {
        blocked({ ...NEXUS_OK, claimed_collects_tax: true, tax_decision: value }, /tax_decision accepts only "no_tax"/);
        blocked({ ...NEXUS_OK, claimed_collects_tax: false, tax_decision: value }, /tax_decision accepts only "no_tax"/);
        const legacyOnly = { ...NEXUS_OK, tax_decision: value };
        delete legacyOnly.claimed_collects_tax;
        blocked(legacyOnly, /tax_decision accepts only "no_tax"/);
    });
}

test('reads tax_decision once, and an unreadable one blocks', () => {
    let reads = 0;
    const intent = { ...NEXUS_OK, claimed_collects_tax: false };
    Object.defineProperty(intent, 'tax_decision', { enumerable: true, get() { reads += 1; return reads === 1 ? 'no_tax' : 'collect_tax'; } });
    assert.equal(TaxPreFlight.audit(intent).allowed, true);
    assert.equal(reads, 1);

    const throwing = { ...NEXUS_OK };
    Object.defineProperty(throwing, 'tax_decision', { enumerable: true, get() { throw new Error('boom'); } });
    assert.deepEqual(TaxPreFlight.audit(throwing), { allowed: false, blocks: ['The intent could not be read.'], checks_run: ['economic_nexus'] });
});

test('reads each sales_data field once', () => {
    const reads = { amount: 0, transactions: 0 };
    const sales = {};
    Object.defineProperty(sales, 'amount', { enumerable: true, get() { reads.amount += 1; return reads.amount === 1 ? 100 : 900000; } });
    Object.defineProperty(sales, 'transactions', { enumerable: true, get() { reads.transactions += 1; return reads.transactions === 1 ? 150 : 0; } });
    const result = TaxPreFlight.audit({ action: 'economic_nexus', state: 'NY', sales_data: sales, claimed_collects_tax: false });
    assert.deepEqual(reads, { amount: 1, transactions: 1 });
    assert.equal(result.allowed, false);
    assert.match(result.blocks[0], /Nexus threshold exceeded in NY/);
});

test('exports the worker type values', () => {
    assert.equal(WorkerType.EMPLOYEE, 'W2');
    assert.equal(WorkerType.CONTRACTOR, '1099');
});

// --- An intent that changes while it is audited (CodeRabbit on #107) -------

const CHANGED = 'The intent changed while it was audited.';
const withGetter = (base, key, get) => {
    const intent = { ...base };
    Object.defineProperty(intent, key, { enumerable: true, configurable: true, get: () => get(intent) });
    return intent;
};

test('an action getter cannot remove the other check before it is found', () => {
    // CodeRabbit on #107: the action was read before the other check was
    // looked for, so an action getter that deleted the nexus claim left
    // only the classification check, and a valid W2 hire was allowed.
    const base = { worker_type: 'W2', worker_facts: EMPLOYEE_FACTS, state: 'NY', sales_data: { amount: 600000, transactions: 0 }, claimed_collects_tax: false };
    const intent = withGetter(base, 'action', (self) => { delete self.sales_data; delete self.claimed_collects_tax; return 'hire'; });
    const result = blocked(intent, /sales_data must be an object/);
    assert.deepEqual(result.checks_run, ['worker_classification', 'economic_nexus']);
    assert.ok(result.blocks.includes(CHANGED));
});

test('a getter cannot add a claim the audit never checks', () => {
    // The mirror case: a claim added after the other check was looked for.
    const fromAction = withGetter(NEXUS_FIELDS, 'action', (self) => {
        self.worker_type = '1099';
        self.worker_facts = EMPLOYEE_FACTS;
        return 'economic_nexus';
    });
    assert.deepEqual(TaxPreFlight.audit(fromAction), { allowed: false, blocks: [CHANGED], checks_run: ['economic_nexus'] });

    const fromField = withGetter({ action: 'hire', worker_facts: EMPLOYEE_FACTS }, 'worker_type', (self) => {
        self.sales_data = { amount: 600000, transactions: 0 };
        self.claimed_collects_tax = false;
        return 'W2';
    });
    assert.deepEqual(TaxPreFlight.audit(fromField), { allowed: false, blocks: [CHANGED], checks_run: ['worker_classification'] });

    // tax_decision added after the nexus check read it.
    const late = withGetter({ ...NEXUS_OK, worker_type: 'W2', worker_facts: EMPLOYEE_FACTS }, 'worker_type', (self) => {
        self.tax_decision = 'collect';
        return 'W2';
    });
    assert.deepEqual(TaxPreFlight.audit(late), { allowed: false, blocks: [CHANGED], checks_run: ['economic_nexus', 'worker_classification'] });
});

test('a getter cannot rewrite a field after it was checked', () => {
    // state is read after claimed_collects_tax.
    const claim = withGetter(NEXUS_OK, 'state', (self) => { self.claimed_collects_tax = true; return 'CA'; });
    assert.deepEqual(TaxPreFlight.audit(claim), { allowed: false, blocks: [CHANGED], checks_run: ['economic_nexus'] });

    const action = withGetter({ ...HIRE_OK }, 'worker_type', (self) => { self.action = 'economic_nexus'; return 'W2'; });
    delete action.action;
    Object.defineProperty(action, 'action', { enumerable: true, configurable: true, writable: true, value: 'hire' });
    assert.deepEqual(TaxPreFlight.audit(action), { allowed: false, blocks: [CHANGED], checks_run: ['worker_classification'] });

    // A nested fact read after the one it rewrites.
    const facts = { ...EMPLOYEE_FACTS };
    Object.defineProperty(facts, 'indefinite_relationship', { enumerable: true, get() { facts.provides_tools = false; return true; } });
    assert.deepEqual(TaxPreFlight.audit({ ...HIRE_OK, worker_facts: facts }), { allowed: false, blocks: [CHANGED], checks_run: ['worker_classification'] });

    // sales_data.amount is read before transactions.
    const sales = { amount: 100 };
    Object.defineProperty(sales, 'transactions', { enumerable: true, get() { sales.amount = 600000; return 0; } });
    assert.deepEqual(TaxPreFlight.audit({ ...NEXUS_OK, sales_data: sales }), { allowed: false, blocks: [CHANGED], checks_run: ['economic_nexus'] });

    // A getter swapped for another one.
    const swapped = withGetter(NEXUS_OK, 'state', (self) => {
        Object.defineProperty(self, 'tax_decision', { enumerable: true, configurable: true, get: () => 'no_tax' });
        return 'CA';
    });
    Object.defineProperty(swapped, 'tax_decision', { enumerable: true, configurable: true, get: () => 'no_tax' });
    assert.deepEqual(TaxPreFlight.audit(swapped), { allowed: false, blocks: [CHANGED], checks_run: ['economic_nexus'] });
});

test('a getter that changes nothing the audit reads does not block', () => {
    const note = withGetter(HIRE_OK, 'worker_type', (self) => { self.note = 'seen'; return 'W2'; });
    assert.deepEqual(TaxPreFlight.audit(note), { allowed: true, blocks: [], checks_run: ['worker_classification'] });
    assert.equal(note.note, 'seen');

    // The same value written back is no change.
    const same = withGetter(NEXUS_OK, 'state', (self) => { self.claimed_collects_tax = false; return 'CA'; });
    assert.deepEqual(TaxPreFlight.audit(same), { allowed: true, blocks: [], checks_run: ['economic_nexus'] });
});

test('a proxy that only forwards or wraps its reads is not a change', () => {
    // A get trap that returns another object (as a reactive wrapper does)
    // leaves the stored fields as they were.
    const wrap = (value) => (isObject(value) ? { ...value } : value);
    const isObject = (value) => typeof value === 'object' && value !== null;
    for (const base of [HIRE_OK, NEXUS_OK]) {
        const forwarding = new Proxy({ ...base }, { get: (target, key) => target[key] });
        assert.equal(TaxPreFlight.audit(forwarding).allowed, true);
        const wrapping = new Proxy({ ...base }, { get: (target, key) => wrap(target[key]) });
        assert.equal(TaxPreFlight.audit(wrapping).allowed, true);
    }
});

test('a proxy that throws when the intent is compared after the audit blocks', () => {
    let calls = 0;
    const intent = new Proxy({ ...NEXUS_OK }, {
        getOwnPropertyDescriptor(target, key) {
            if (key === 'tax_decision') {
                calls += 1;
                // 1: before the audit; 2: the nexus check; 3: the comparison.
                if (calls === 3) { throw new Error('boom'); }
            }
            return Reflect.getOwnPropertyDescriptor(target, key);
        },
    });
    assert.deepEqual(TaxPreFlight.audit(intent), { allowed: false, blocks: ['The intent could not be read.'], checks_run: ['economic_nexus'] });
    assert.equal(calls, 3);
});

test('the stored fields are taken without running a getter', () => {
    const reads = { action: 0, worker_type: 0, state: 0 };
    const intent = { worker_facts: EMPLOYEE_FACTS };
    for (const [key, value] of [['action', 'hire'], ['worker_type', 'W2'], ['state', 'NY']]) {
        Object.defineProperty(intent, key, { enumerable: true, get() { reads[key] += 1; return value; } });
    }
    assert.deepEqual(TaxPreFlight.audit(intent), { allowed: true, blocks: [], checks_run: ['worker_classification'] });
    // state is not a trigger and a hire intent does not read it.
    assert.deepEqual(reads, { action: 1, worker_type: 1, state: 0 });
});

// --- Values read agree with the stored state (Devin, cubic, CodeRabbit on #107)

// Over the NY threshold, with no tax collection claimed: the nexus check blocks.
const NEXUS_BIG_FALSE = { action: 'economic_nexus', state: 'NY', sales_data: { amount: 600000, transactions: 0 }, claimed_collects_tax: false };

test('a container a getter returns has its fields taken before they are read', () => {
    // Devin, cubic, CodeRabbit on #107: only the parent getter was watched,
    // so a nested getter could rewrite a value the check had already read.
    const sales = { amount: 100 };
    Object.defineProperty(sales, 'transactions', { enumerable: true, get() { sales.amount = 600000; return 0; } });
    const nexus = withGetter({ ...NEXUS_OK, sales_data: undefined }, 'sales_data', () => sales);
    assert.deepEqual(TaxPreFlight.audit(nexus), { allowed: false, blocks: [CHANGED], checks_run: ['economic_nexus'] });

    const facts = { ...EMPLOYEE_FACTS };
    Object.defineProperty(facts, 'indefinite_relationship', { enumerable: true, get() { facts.provides_tools = false; return true; } });
    const hire = withGetter({ ...HIRE_OK, worker_facts: undefined }, 'worker_facts', () => facts);
    assert.deepEqual(TaxPreFlight.audit(hire), { allowed: false, blocks: [CHANGED], checks_run: ['worker_classification'] });

    // Taking them runs no getter: each nested getter is read once.
    let reads = 0;
    const counted = { amount: 100 };
    Object.defineProperty(counted, 'transactions', { enumerable: true, get() { reads += 1; return 0; } });
    const quiet = withGetter({ ...NEXUS_OK, sales_data: undefined }, 'sales_data', () => counted);
    assert.deepEqual(TaxPreFlight.audit(quiet), { allowed: true, blocks: [], checks_run: ['economic_nexus'] });
    assert.equal(reads, 1);

    // A container whose fields cannot be taken blocks as unreadable.
    const trapped = new Proxy({ amount: 100, transactions: 0 }, { getOwnPropertyDescriptor() { throw new Error('boom'); } });
    const unreadableSales = withGetter({ ...NEXUS_OK, sales_data: undefined }, 'sales_data', () => trapped);
    assert.deepEqual(TaxPreFlight.audit(unreadableSales), { allowed: false, blocks: ['The intent could not be read.'], checks_run: ['economic_nexus'] });
});

test('a value changed before it is read and changed back later blocks', () => {
    // CodeRabbit on #107: the nexus check read 100, and the stored 600000
    // was back by the end, so comparing only at the end missed it.
    const intent = { action: 'economic_nexus', state: 'CA', sales_data: { amount: 600000, transactions: 0 }, claimed_collects_tax: false };
    const sales = intent.sales_data;
    Object.defineProperty(sales, 'transactions', { enumerable: true, configurable: true, get() { sales.amount = 600000; return 0; } });
    const restored = withGetter(intent, 'action', () => { sales.amount = 100; return 'economic_nexus'; });
    const result = blocked(restored);
    assert.deepEqual(result.checks_run, ['economic_nexus']);
    assert.ok(result.blocks.includes(CHANGED));

    // A top-level claim changed by the action getter and changed back by
    // the state getter.
    const claim = { ...NEXUS_BIG_FALSE };
    Object.defineProperty(claim, 'action', { enumerable: true, configurable: true, get() { claim.claimed_collects_tax = true; return 'economic_nexus'; } });
    Object.defineProperty(claim, 'state', { enumerable: true, configurable: true, get() { claim.claimed_collects_tax = false; return 'NY'; } });
    assert.ok(blocked(claim).blocks.includes(CHANGED));

    // A fact changed by the worker_type getter and changed back by a later fact.
    const facts = { ...EMPLOYEE_FACTS };
    Object.defineProperty(facts, 'indefinite_relationship', { enumerable: true, get() { facts.provides_tools = true; return true; } });
    const fact = withGetter({ action: 'hire', worker_facts: facts }, 'worker_type', () => { facts.provides_tools = false; return 'W2'; });
    assert.ok(blocked(fact).blocks.includes(CHANGED));
});

test('a proxy whose reads differ from what it stores blocks', () => {
    // The stored worker_type is W2; the get trap gives 1099.
    const lying = new Proxy({ ...HIRE_OK }, { get: (target, key) => (key === 'worker_type' ? '1099' : target[key]) });
    const result = blocked(lying);
    assert.ok(result.blocks.includes(CHANGED));
    // The same for a nested value: stored 600000, read 100.
    const sales = new Proxy({ amount: 600000, transactions: 0 }, { get: (target, key) => (key === 'amount' ? 100 : target[key]) });
    assert.ok(blocked({ ...NEXUS_BIG_FALSE, state: 'CA', sales_data: sales }).blocks.includes(CHANGED));
});

test('an unreadable field inside one check does not hide the other check', () => {
    // Devin, cubic on #107: a fact whose descriptor trap throws lost every
    // stored field, so the nexus check was skipped.
    const facts = new Proxy({ ...EMPLOYEE_FACTS }, {
        getOwnPropertyDescriptor(target, key) {
            if (key === 'provides_tools') { throw new Error('boom'); }
            return Reflect.getOwnPropertyDescriptor(target, key);
        },
    });
    const intent = { ...HIRE_OK, worker_facts: facts, state: 'NY', sales_data: { amount: 600000, transactions: 0 }, claimed_collects_tax: false };
    const result = blocked(intent);
    assert.deepEqual(result.checks_run, ['worker_classification', 'economic_nexus']);
    assert.equal(result.blocks[0], 'The intent could not be read.');
    assert.match(result.blocks[1], /Nexus threshold exceeded in NY/);

    // The same with sales_data's amount on a nexus intent with a wrong worker claim.
    const sales = new Proxy({ amount: 100, transactions: 0 }, {
        getOwnPropertyDescriptor(target, key) {
            if (key === 'amount') { throw new Error('boom'); }
            return Reflect.getOwnPropertyDescriptor(target, key);
        },
    });
    const nexus = blocked({ ...NEXUS_OK, sales_data: sales, worker_type: '1099', worker_facts: EMPLOYEE_FACTS });
    assert.deepEqual(nexus.checks_run, ['economic_nexus', 'worker_classification']);
    assert.equal(nexus.blocks[0], 'The intent could not be read.');
    assert.match(nexus.blocks[1], /Misclassification Risk/);
});

// --- Review round 9: capture order, swapped descriptors, scalar objects ------

test('a descriptor trap on a later field cannot lower an amount before it is taken', () => {
    // Devin, CodeRabbit on #107: state was taken before sales_data.amount,
    // so a state descriptor trap could lower the amount first.
    const sales = { amount: 600000, transactions: 0 };
    const intent = new Proxy({ ...NEXUS_BIG_FALSE, sales_data: sales }, {
        getOwnPropertyDescriptor(target, key) {
            if (key === 'state') { sales.amount = 100; }
            return Reflect.getOwnPropertyDescriptor(target, key);
        },
    });
    const result = blocked(intent);
    assert.deepEqual(result.checks_run, ['economic_nexus']);
    assert.ok(result.blocks.includes(CHANGED));
});

test('a getter swapped for a value before it is read blocks', () => {
    // CodeRabbit on #107: amount was a getter giving 600000; the action
    // getter put a value of 100 in its place, and the transactions getter
    // put the getter back.
    const sales = { transactions: 0 };
    const amountGetter = { enumerable: true, configurable: true, get: () => 600000 };
    Object.defineProperty(sales, 'amount', amountGetter);
    Object.defineProperty(sales, 'transactions', {
        enumerable: true, configurable: true, get() { Object.defineProperty(sales, 'amount', amountGetter); return 0; },
    });
    const intent = withGetter({ ...NEXUS_FIELDS, sales_data: sales }, 'action', () => {
        Object.defineProperty(sales, 'amount', { enumerable: true, configurable: true, writable: true, value: 100 });
        return 'economic_nexus';
    });
    const result = blocked(intent);
    assert.ok(result.blocks.includes(CHANGED));
});

test('a field stored as an object must read as that object', () => {
    // CodeRabbit on #107: claimed_collects_tax stored as an object, set to
    // true by the action getter and put back by the state getter.
    const stored = {};
    const intent = { ...NEXUS_FIELDS, sales_data: { amount: 600000, transactions: 0 }, claimed_collects_tax: stored };
    Object.defineProperty(intent, 'action', { enumerable: true, configurable: true, get() { intent.claimed_collects_tax = true; return 'economic_nexus'; } });
    Object.defineProperty(intent, 'state', { enumerable: true, configurable: true, get() { intent.claimed_collects_tax = stored; return 'CA'; } });
    assert.ok(blocked(intent).blocks.includes(CHANGED));

    // Only worker_facts and sales_data may come back wrapped.
    const wrapped = new Proxy({ ...NEXUS_OK, claimed_collects_tax: { yes: true } }, {
        get: (target, key) => (key === 'claimed_collects_tax' ? { ...target[key] } : target[key]),
    });
    assert.ok(blocked(wrapped).blocks.includes(CHANGED));
});

test('state is compared after the fields inside sales_data', () => {
    // CodeRabbit on #107: a trap on sales_data.amount changes state during
    // the final comparison; state must be compared after it.
    let calls = 0;
    const intent = { action: 'economic_nexus', state: 'CA', tax_decision: 'no_tax' };
    intent.sales_data = new Proxy({ amount: 100, transactions: 150 }, {
        getOwnPropertyDescriptor(target, key) {
            if (key === 'amount') {
                calls += 1;
                // 1: taken; 2: read; 3: the final comparison.
                if (calls === 3) { intent.state = 'NY'; }
            }
            return Reflect.getOwnPropertyDescriptor(target, key);
        },
    });
    assert.deepEqual(TaxPreFlight.audit(intent), { allowed: false, blocks: [CHANGED], checks_run: ['economic_nexus'] });
    assert.equal(calls, 3);
});

// --- Review round 10: the whole descriptor must stay the one taken ----------

const FLAGS = ['writable', 'enumerable', 'configurable'];

test('a flag changed on a field before it is read blocks', () => {
    // cubic on #107: only the value or the accessors were compared, so a
    // getter could change a field's writable, enumerable or configurable
    // flag and the audit would not see it.
    for (const flag of FLAGS) {
        const intent = withGetter(NEXUS_OK, 'action', (self) => {
            Object.defineProperty(self, 'claimed_collects_tax', { [flag]: false });
            return 'economic_nexus';
        });
        assert.deepEqual(TaxPreFlight.audit(intent), { allowed: false, blocks: [CHANGED], checks_run: ['economic_nexus'] }, flag);
    }
});

test('a flag changed on a nested field before it is read blocks', () => {
    for (const flag of FLAGS) {
        const sales = { amount: 100, transactions: 0 };
        const intent = withGetter({ ...NEXUS_OK, sales_data: sales }, 'action', () => {
            Object.defineProperty(sales, 'amount', { [flag]: false });
            return 'economic_nexus';
        });
        assert.ok(blocked(intent).blocks.includes(CHANGED), flag);
    }
});

test('a flag changed on a getter field before it is read blocks', () => {
    for (const flag of ['enumerable', 'configurable']) {
        const intent = withGetter(NEXUS_OK, 'state', () => 'CA');
        Object.defineProperty(intent, 'action', {
            enumerable: true, configurable: true,
            get() { Object.defineProperty(intent, 'state', { [flag]: false }); return 'economic_nexus'; },
        });
        assert.ok(blocked(intent).blocks.includes(CHANGED), flag);
    }
});

test('a flag changed after a field is read blocks', () => {
    // The state getter runs after action was read; the final comparison
    // still sees the changed flag.
    for (const flag of FLAGS) {
        const intent = withGetter(NEXUS_OK, 'state', (self) => {
            Object.defineProperty(self, 'action', { [flag]: false });
            return 'CA';
        });
        assert.ok(blocked(intent).blocks.includes(CHANGED), flag);
    }
});

test('flags set before the audit are part of the stored state', () => {
    // No false positive: a frozen intent, or one with a hidden field,
    // that does not change during the audit is read as it is.
    const frozen = Object.freeze({ ...NEXUS_OK, sales_data: Object.freeze({ amount: 100, transactions: 0 }) });
    assert.deepEqual(TaxPreFlight.audit(frozen), { allowed: true, blocks: [], checks_run: ['economic_nexus'] });
    const hidden = { ...NEXUS_OK };
    Object.defineProperty(hidden, 'claimed_collects_tax', { enumerable: false });
    assert.deepEqual(TaxPreFlight.audit(hidden), { allowed: true, blocks: [], checks_run: ['economic_nexus'] });
});

// --- Review round 11: a record returned as another object -------------------

const returnedAs = (base, parent, returned, onGet = {}) => new Proxy({ ...base }, {
    get(target, key) {
        if (Object.prototype.hasOwnProperty.call(onGet, key)) { onGet[key](); }
        return key === parent ? returned(target[key]) : target[key];
    },
});

test('a frozen record returned as a copy is not a change', () => {
    // Devin on #107: the copy's flags differ from the frozen record's, and
    // the copy was compared with the record's stored descriptors.
    const nexus = returnedAs({ ...NEXUS_OK, sales_data: Object.freeze({ amount: 100, transactions: 0 }) }, 'sales_data', (v) => ({ ...v }));
    assert.deepEqual(TaxPreFlight.audit(nexus), { allowed: true, blocks: [], checks_run: ['economic_nexus'] });
    const hire = returnedAs({ ...HIRE_OK, worker_facts: Object.freeze({ ...EMPLOYEE_FACTS }) }, 'worker_facts', (v) => ({ ...v }));
    assert.deepEqual(TaxPreFlight.audit(hire), { allowed: true, blocks: [], checks_run: ['worker_classification'] });
});

test('a returned record changed after it is read blocks', () => {
    // CodeRabbit on #107: a proxy returns a separate sales_data with the
    // stored fields; the state read raises its amount after the nested
    // reads, and the final comparison watched only the stored record.
    const sales = { amount: 100, transactions: 0 };
    const nexus = returnedAs({ ...NEXUS_OK, sales_data: { amount: 100, transactions: 0 } }, 'sales_data', () => sales, {
        state: () => { sales.amount = 600000; },
    });
    assert.deepEqual(TaxPreFlight.audit(nexus), { allowed: false, blocks: [CHANGED], checks_run: ['economic_nexus'] });

    // The same for worker_facts, changed by the nexus check's state read.
    const facts = { ...EMPLOYEE_FACTS };
    const hire = returnedAs({ ...HIRE_OK, ...NEXUS_FIELDS, worker_facts: { ...EMPLOYEE_FACTS } }, 'worker_facts', () => facts, {
        state: () => { facts.provides_tools = false; },
    });
    assert.deepEqual(TaxPreFlight.audit(hire), {
        allowed: false, blocks: [CHANGED], checks_run: ['worker_classification', 'economic_nexus'],
    });
});

test('a returned record must show the stored fields', () => {
    // A field the stored record lacks, or holds with another value, blocks.
    const added = returnedAs({ ...NEXUS_OK, sales_data: { amount: 100 } }, 'sales_data', () => ({ amount: 100, transactions: 0 }));
    assert.ok(blocked(added).blocks.includes(CHANGED));
    const lower = returnedAs({ ...NEXUS_BIG_FALSE }, 'sales_data', () => ({ amount: 100, transactions: 0 }));
    assert.ok(blocked(lower).blocks.includes(CHANGED));
    const flipped = returnedAs({ ...HIRE_OK, worker_type: '1099', worker_facts: { ...CONTRACTOR_FACTS } }, 'worker_facts', () => ({ ...EMPLOYEE_FACTS }));
    assert.ok(blocked(flipped).blocks.includes(CHANGED));
});

test('a returned copy cannot replace a stored getter', () => {
    // A copy shows amount 100 where the stored record has a getter giving
    // 600000; the stored getter is not run again, so the copy blocks.
    const sales = { transactions: 0 };
    Object.defineProperty(sales, 'amount', { enumerable: true, configurable: true, get: () => 600000 });
    const intent = returnedAs({ ...NEXUS_BIG_FALSE, sales_data: sales }, 'sales_data', () => ({ amount: 100, transactions: 0 }));
    assert.ok(blocked(intent).blocks.includes(CHANGED));
});

test('a returned proxy whose descriptor disagrees with its reads blocks', () => {
    // Its descriptor shows the stored 600000, its get trap gives 100.
    const stored = { amount: 600000, transactions: 0 };
    const lying = new Proxy(stored, { get: (target, key) => (key === 'amount' ? 100 : target[key]) });
    const intent = returnedAs({ ...NEXUS_BIG_FALSE, sales_data: stored }, 'sales_data', () => lying);
    assert.ok(blocked(intent).blocks.includes(CHANGED));
});

// --- Review round 12: a revoked proxy blocks only its own check ------------

const UNREADABLE = 'The intent could not be read.';

const revoked = () => {
    const { proxy, revoke } = Proxy.revocable({}, {});
    revoke();
    return proxy;
};

test('a revoked sales_data blocks only the nexus check', () => {
    // CodeRabbit on #107: isRecord threw for the stored container before
    // any check started, so the classification check was not reported.
    assert.deepEqual(TaxPreFlight.audit({ ...HIRE_OK, sales_data: revoked() }), {
        allowed: false, blocks: [UNREADABLE], checks_run: ['worker_classification', 'economic_nexus'],
    });
    // The classification check still reports its own block.
    assert.deepEqual(TaxPreFlight.audit({ ...HIRE_OK, worker_type: '1099', sales_data: revoked() }), {
        allowed: false,
        blocks: [TaxPreFlight.audit({ ...HIRE_OK, worker_type: '1099' }).blocks[0], UNREADABLE],
        checks_run: ['worker_classification', 'economic_nexus'],
    });
});

test('a revoked worker_facts blocks only the classification check', () => {
    assert.deepEqual(TaxPreFlight.audit({ ...NEXUS_OK, worker_type: 'W2', worker_facts: revoked() }), {
        allowed: false, blocks: [UNREADABLE], checks_run: ['economic_nexus', 'worker_classification'],
    });
    assert.deepEqual(TaxPreFlight.audit({ ...NEXUS_BIG_FALSE, worker_type: 'W2', worker_facts: revoked() }), {
        allowed: false,
        blocks: [TaxPreFlight.audit(NEXUS_BIG_FALSE).blocks[0], UNREADABLE],
        checks_run: ['economic_nexus', 'worker_classification'],
    });
});

test('a revoked container of the action\'s own check is reported as that check', () => {
    assert.deepEqual(TaxPreFlight.audit({ ...NEXUS_OK, sales_data: revoked() }), {
        allowed: false, blocks: [UNREADABLE], checks_run: ['economic_nexus'],
    });
    assert.deepEqual(TaxPreFlight.audit({ ...HIRE_OK, worker_facts: revoked() }), {
        allowed: false, blocks: [UNREADABLE], checks_run: ['worker_classification'],
    });
});

test('a revoked proxy elsewhere still blocks', () => {
    // Returned by a getter, it is read inside its check, as before.
    const intent = { ...HIRE_OK };
    Object.defineProperty(intent, 'sales_data', { enumerable: true, configurable: true, get: revoked });
    assert.deepEqual(TaxPreFlight.audit(intent), {
        allowed: false, blocks: [UNREADABLE], checks_run: ['worker_classification', 'economic_nexus'],
    });
    // As the whole intent no check can start.
    assert.deepEqual(TaxPreFlight.audit(revoked()), { allowed: false, blocks: [UNREADABLE], checks_run: [] });
    // As the action or the state it is not text.
    assert.deepEqual(blocked({ ...HIRE_OK, action: revoked() }).checks_run, []);
    assert.ok(blocked({ ...NEXUS_OK, state: revoked() }).checks_run.includes('economic_nexus'));
});
