// #71: TaxPreFlight.audit fails closed, and the classification prong follows
// the Python contract (boolean facts, ambiguous facts block, closed claim
// vocabulary). Also the non-ASCII state fold in NexusGuard.
const assert = require('node:assert/strict');
const { test } = require('node:test');
const { TaxPreFlight, ClassificationGuard, NexusGuard, WorkerType, canonicalWorkerType } = require('../dist/index.js');

const EMPLOYEE_FACTS = { provides_tools: true, reimburses_expenses: true, indefinite_relationship: true };
const CONTRACTOR_FACTS = { provides_tools: false, reimburses_expenses: false, indefinite_relationship: false };
const NEXUS_OK = { state: 'CA', sales_data: { amount: 100, transactions: 0 }, claimed_collects_tax: false };

const blocked = (intent, pattern) => {
    const result = TaxPreFlight.audit(intent);
    assert.equal(result.allowed, false, JSON.stringify(intent));
    if (pattern) {
        assert.match(result.blocks.join(' | '), pattern);
    }
    return result;
};

// --- Intake -----------------------------------------------------------------

for (const intent of [null, undefined, 'raw-response-text', '', 0, 42, true, false, [], [EMPLOYEE_FACTS], () => ({})]) {
    test(`blocks a non-object intent without throwing (${typeof intent} ${JSON.stringify(intent)})`, () => {
        const result = blocked(intent, /Intent must be an object/);
        assert.deepEqual(result.checks_run, []);
    });
}

test('blocks an empty intent: no check ran', () => {
    const result = blocked({}, /No verification check ran/);
    assert.deepEqual(result.checks_run, []);
});

test('blocks an intent with only unrelated fields', () => {
    blocked({ amount: 5000, vendor: 'ACME', service_type: 'professional_fees' }, /No verification check ran/);
});

test('ignores inherited fields: they do not run or satisfy a check', () => {
    const inherited = Object.create({ worker_type: 'W2', worker_facts: EMPLOYEE_FACTS });
    blocked(inherited, /No verification check ran/);
});

// --- Action -----------------------------------------------------------------

for (const action of ['hire', 'HIRE', ' hire ', 'Hire', 'hire_worker', 'hire worker', 'Hire Worker', 'worker_classification']) {
    test(`accepts the hire action spelled ${JSON.stringify(action)}`, () => {
        const result = TaxPreFlight.audit({ action, worker_type: 'W2', worker_facts: EMPLOYEE_FACTS });
        assert.equal(result.allowed, true);
        assert.deepEqual(result.checks_run, ['worker_classification']);
    });
}

for (const action of ['economic_nexus', 'Economic Nexus', 'ECONOMIC_NEXUS', 'sales_tax_check', 'sales tax assessment']) {
    test(`accepts the nexus action spelled ${JSON.stringify(action)}`, () => {
        const result = TaxPreFlight.audit({ action, ...NEXUS_OK });
        assert.equal(result.allowed, true);
        assert.deepEqual(result.checks_run, ['economic_nexus']);
    });
}

for (const action of [
    'pay_invoice', 'corporate_action', 'trade_tax', 'fire', 'hires', 'hired', 'hiring', 'hire-worker',
    'economic__nexus', 'economic-nexus', '', ' ', null, undefined, 42, true, {}, ['hire'],
    'hire​', '​hire', 'hіre', 'ｈｉｒｅ', 'hire ', ' hire', 'HIREİ',
]) {
    test(`blocks the unsupported action ${JSON.stringify(action)}`, () => {
        const result = blocked({ action, worker_type: 'W2', worker_facts: EMPLOYEE_FACTS, ...NEXUS_OK }, /Unsupported action/);
        assert.deepEqual(result.checks_run, []);
    });
}

test('an action runs only its own check', () => {
    // A hire intent that also carries passing nexus fields: only
    // classification runs, so missing worker fields still block.
    const result = blocked({ action: 'hire', ...NEXUS_OK }, /worker_facts must be an object/);
    assert.deepEqual(result.checks_run, ['worker_classification']);

    const nexus = TaxPreFlight.audit({ action: 'economic_nexus', worker_type: '1099', worker_facts: EMPLOYEE_FACTS, ...NEXUS_OK });
    assert.equal(nexus.allowed, true);
    assert.deepEqual(nexus.checks_run, ['economic_nexus']);
});

test('without an action, every check whose fields are present runs', () => {
    const result = blocked({ worker_type: '1099', worker_facts: EMPLOYEE_FACTS, ...NEXUS_OK }, /Misclassification Risk/);
    assert.deepEqual(result.checks_run, ['worker_classification', 'economic_nexus']);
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
        blocked({ worker_type: 'W2', worker_facts }, /worker_facts must be an object/);
    });
}

for (const bad of ['true', 'false', 'no', 1, 0, null, undefined, {}, []]) {
    test(`blocks a worker fact given as ${JSON.stringify(bad)}`, () => {
        for (const name of ['provides_tools', 'reimburses_expenses', 'indefinite_relationship']) {
            blocked({ worker_type: '1099', worker_facts: { ...CONTRACTOR_FACTS, [name]: bad } }, new RegExp(`worker_facts\\.${name} must be a boolean`));
        }
    });
}

test('blocks a missing worker fact', () => {
    for (const name of ['provides_tools', 'reimburses_expenses', 'indefinite_relationship']) {
        const facts = { ...CONTRACTOR_FACTS };
        delete facts[name];
        blocked({ worker_type: '1099', worker_facts: facts }, /must be a boolean/);
    }
});

test('a worker_type alone runs classification and blocks', () => {
    const result = blocked({ worker_type: '1099' }, /worker_facts must be an object/);
    assert.deepEqual(result.checks_run, ['worker_classification']);
});

test('worker_facts alone run classification and block on the missing claim', () => {
    blocked({ worker_facts: EMPLOYEE_FACTS }, /worker_type must be one of/);
    blocked({ worker_facts: CONTRACTOR_FACTS }, /worker_type must be one of/);
});

const VALID_CLAIMS = [
    ['W2', 'W2'], ['w2', 'W2'], ['W-2', 'W2'], ['w_2', 'W2'], ['W 2', 'W2'], ['W--2', 'W2'],
    ['employee', 'W2'], ['EMPLOYEE', 'W2'], ['Employee', 'W2'],
    ['1099', '1099'], ['1099-NEC', '1099'], ['1099_nec', '1099'], ['1099 nec', '1099'], ['1099NEC', '1099'],
    ['contractor', '1099'], ['Independent Contractor', '1099'], ['independent-contractor', '1099'],
    ['independent_contractor', '1099'], ['independentcontractor', '1099'], ['Independent  Contractor', '1099'],
    [' W2 ', 'W2'], ['W2\t', 'W2'], ['\nW2', 'W2'], ['\r\n1099\r\n', '1099'],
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
    'contractor, not W-2', 'W.2', 'W/2', 'W2!', 'W2.', 'W​2', 'W2​', '﻿W2', 'W2 ', ' W2',
    'W2 ', 'ЕMPLOYEE', 'ΕMPLOYEE', 'Ｗ２', 'W２', '１099', 'W̲' + '2',
    'W' + '2'.repeat(100000), 0, 2, 1099, null, undefined, false, true, {}, ['W2'],
];
for (const claim of INVALID_CLAIMS) {
    const label = typeof claim === 'string' && claim.length > 40 ? `${claim.slice(0, 10)}... (${claim.length} chars)` : JSON.stringify(claim);
    test(`refuses the claim ${label}`, () => {
        assert.equal(canonicalWorkerType(claim), null);
        blocked({ action: 'hire', worker_type: claim, worker_facts: EMPLOYEE_FACTS }, /worker_type must be one of/);
        blocked({ action: 'hire', worker_type: claim, worker_facts: CONTRACTOR_FACTS }, /worker_type must be one of/);
    });
}

test('canonicalWorkerType ignores prototype keys', () => {
    for (const claim of ['constructor', '__proto__', 'toString', 'hasOwnProperty', 'valueOf']) {
        assert.equal(canonicalWorkerType(claim), null);
    }
});

test('reads the claim and the facts once', () => {
    let claimReads = 0;
    let factReads = 0;
    const facts = {};
    Object.defineProperty(facts, 'provides_tools', { enumerable: true, get() { factReads += 1; return factReads === 1; } });
    facts.reimburses_expenses = true;
    facts.indefinite_relationship = true;
    const intent = { action: 'hire', worker_facts: facts };
    Object.defineProperty(intent, 'worker_type', { enumerable: true, get() { claimReads += 1; return claimReads === 1 ? 'W2' : '1099'; } });

    const result = TaxPreFlight.audit(intent);
    assert.equal(claimReads, 1);
    assert.equal(factReads, 1);
    assert.equal(result.allowed, true);
});

// --- Nexus ------------------------------------------------------------------

test('blocks a nexus intent without a transaction count', () => {
    blocked({ state: 'NY', sales_data: { amount: 100 }, claimed_collects_tax: false }, /sales_data\.transactions is required/);
    blocked({ state: 'CA', sales_data: { amount: 100 }, claimed_collects_tax: false }, /sales_data\.transactions is required/);
    blocked({ state: 'NY', sales_data: { amount: 100, transactions: undefined }, claimed_collects_tax: false }, /finite numeric value/);
});

test('blocks the NY count prong it can no longer skip', () => {
    // 0.3.0 allowed this: the omitted count read as 0.
    blocked({ state: 'NY', sales_data: { amount: 100, transactions: 150 }, claimed_collects_tax: false }, /Nexus threshold exceeded in NY/);
});

test('checkNexus requires the count only for a state with a count prong', () => {
    assert.match(NexusGuard.checkNexus('NY', 100, undefined, false).error, /transactions is required for NY/);
    assert.deepEqual(NexusGuard.checkNexus('CA', 100, undefined, false), { verified: true });
    assert.deepEqual(NexusGuard.checkNexus('FL', 200000, undefined, true), { verified: true });
});

for (const state of ['ﬂ', 'ıl', 'ıL', 'F​L', 'ＦＬ', 'СА', 'CА', ' CA', 'CA ', 'C A', 'CAL', '__proto__', 'constructor', 'toString', 'hasOwnProperty']) {
    test(`does not read the state ${JSON.stringify(state)} as a configured state`, () => {
        assert.match(NexusGuard.checkNexus(state, 200000, 0, true).error, /not in configured nexus threshold table/);
        blocked({ state, sales_data: { amount: 200000, transactions: 0 }, claimed_collects_tax: true }, /not in configured nexus threshold table/);
    });
}

test('ASCII state codes are still case-insensitive', () => {
    for (const state of ['fl', 'Fl', 'FL', 'ny', 'Ca', 'tX']) {
        const expected = NexusGuard.checkNexus(state.toUpperCase(), 200000, 0, true);
        assert.equal(NexusGuard.checkNexus(state, 200000, 0, true).verified, expected.verified);
        assert.doesNotMatch(NexusGuard.checkNexus(state, 200000, 0, true).error || '', /not in configured/);
    }
});

test('reads sales_data fields once', () => {
    let reads = 0;
    const sales = { amount: 100 };
    Object.defineProperty(sales, 'transactions', { enumerable: true, get() { reads += 1; return reads === 1 ? 150 : 0; } });
    // Called directly: the blocked() helper stringifies the intent, which
    // would run the getter again.
    const result = TaxPreFlight.audit({ state: 'NY', sales_data: sales, claimed_collects_tax: false });
    assert.equal(reads, 1);
    assert.equal(result.allowed, false);
    assert.match(result.blocks[0], /Nexus threshold exceeded in NY/);
    assert.deepEqual(result.checks_run, ['economic_nexus']);
});

test('exports the worker type values', () => {
    assert.equal(WorkerType.EMPLOYEE, 'W2');
    assert.equal(WorkerType.CONTRACTOR, '1099');
});
