// Run with: node tests/auth_connection_regression.cjs
// Exercises the shipped account-refresh functions in an isolated VM; no browser/network.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const {test} = require('node:test');

const source = fs.readFileSync(path.join(__dirname, '../static/app.js'), 'utf8');
const names = ['invalidateMeRequest', 'showAuthConnectionIssue', 'renderAuthIdentity',
  'setAuthed', 'apiFetch', 'isCurrentMeRequest', 'loadMe', 'retryAuthConnection',
  'recoverAuthConnection', 'logout', 'submitAuth', 'loadPaymentAvailability'];
function shippedFunction(name) {
  const start = source.search(new RegExp(`^(?:async )?function ${name}\\(`, 'm'));
  assert.ok(start >= 0, `${name} exists in app.js`);
  const tail = source.slice(start);
  const next = tail.slice(1).search(/^(?:async )?function \w+\(/m);
  return next < 0 ? tail : tail.slice(0, next + 1);
}
function deferred() {
  let resolve, reject;
  const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
  return {promise, resolve, reject};
}
function response(status, body, invalidJson = false) {
  return {status, ok: status >= 200 && status < 300,
    json: async () => { if (invalidJson) throw new SyntaxError('invalid JSON'); return body; }};
}
const user = id => ({id, phone: `+86138000000${String(id).padStart(2, '0')}`, role: 'user', status: 'active'});
const account = id => ({user: user(id), credits: {balance: 35, frozen: 5}});

function fixture({banner = true} = {}) {
  const elements = new Map();
  const counters = {modal: 0, switches: 0, jobs: 0, credits: 0, formReset: 0, events: 0, paymentCloses: 0, creditLoads: 0};
  function element(selector) {
    if (!banner && selector === '#auth-connection-status') return null;
    if (!elements.has(selector)) elements.set(selector, {style: {}, hidden: true, disabled: false,
      textContent: '', innerHTML: '', value: '',
      replaceChildren() { this.innerHTML = ''; this.textContent = ''; },
      reset() { counters.formReset++; }, reportValidity: () => true});
    return elements.get(selector);
  }
  element('#auth-form').elements = {phone: {value: '13800000001'}, code: {value: '123456'}};
  element('#auth-code').value = '123456';
  element('#job-list').innerHTML = 'existing task cards';
  element('#job-form').value = 'unfinished video configuration';
  const queue = [], calls = [], timers = new Map();
  let timerId = 0, now = 100000;
  const context = vm.createContext({console, AbortController, Promise, Map,
    document: {querySelector: element},
    Date: {now: () => now},
    setTimeout(fn, ms) { const id = ++timerId; timers.set(id, {fn, ms}); return id; },
    clearTimeout(id) { timers.delete(id); },
    fetch(url, options = {}) {
      calls.push({url, options});
      assert.ok(queue.length, `unexpected network request: ${url}`);
      return queue.shift()(options);
    },
    closeAuthModal() { counters.modal++; element('#auth-code').value = ''; },
    closePaymentDialog() { counters.paymentCloses++; },
    loadCreditsPanel() { counters.creditLoads++; },
    updateCreditUI() { counters.credits++; }, updateBillingPreview() {},
    clearJobProgress() {}, renderJobCompletionNotice() {}, updateTaskCounts() {},
    setRightRailView() {}, switchWorkspaceView() { counters.switches++; },
    refreshJobList() { counters.jobs++; },
    isPhoneAuthMode: () => true, updatePhoneCodeButton() {},
    authDisplayMessage: message => message,
    readAuthResponse: resp => resp.json(),
  });
  const declarations = source.slice(0, source.indexOf('const PRICING_RULES'));
  vm.runInContext(declarations + '\n' + names.map(shippedFunction).join('\n') + `
    globalThis.hooks = {loadMe, apiFetch, setAuthed, logout, retryAuthConnection,
      recoverAuthConnection, submitAuth, loadPaymentAvailability,
      prepareLogin() { phoneStatus = {enabled:true}; },
      seed(id) { setAuthed({id, phone:'+8613800000001', role:'user', status:'active'});
        currentCredits = {balance:90, frozen:10}; allJobs = [{id:'existing-task'}]; },
      snapshot() { return {user:currentUser, credits:currentCredits, jobs:allJobs,
        known:authStatusKnown, version:authStateVersion, connection:authConnectionIssue,
        action:authConnectionAction, paymentsEnabled, purchased:[...purchasedPaymentPlans],
        availablePlans:creditPlans}; }};
  `, context);
  const hooks = context.hooks;
  return {hooks, calls, counters, element, timers,
    enqueue(value) { queue.push(() => Promise.resolve(value)); },
    fail(error = new TypeError('offline')) { queue.push(() => Promise.reject(error)); },
    pending({abortable = false} = {}) {
      const pending = deferred();
      queue.push(options => {
        if (abortable) options.signal.addEventListener('abort', () => pending.reject(new Error('aborted')), {once:true});
        return pending.promise;
      });
      return pending;
    },
    seed(id = 1) {
      hooks.seed(id);
      Object.keys(counters).forEach(key => { counters[key] = 0; });
      element('#auth-code').value = '123456';
    },
    advance(ms) { now += ms; },
    timeout() { [...timers.values()].filter(timer => timer.ms === 10000).forEach(timer => timer.fn()); },
  };
}
function assertPreserved(f) {
  const state = f.hooks.snapshot();
  assert.equal(state.user.id, 1);
  assert.equal(state.credits.balance, 90);
  assert.equal(state.jobs[0].id, 'existing-task');
  assert.equal(f.element('#job-list').innerHTML, 'existing task cards');
  assert.equal(f.element('#job-form').value, 'unfinished video configuration');
  assert.equal(f.element('#auth-code').value, '123456');
  assert.equal(f.counters.modal, 0);
  assert.equal(f.counters.switches, 0);
  assert.equal(f.counters.jobs, 0);
  assert.equal(f.counters.credits, 0);
  assert.equal(f.counters.paymentCloses, 0);
}

for (const failure of ['offline', '503', 'invalid JSON', 'malformed identity', 'missing credits', '403']) {
  test(`${failure} preserves confirmed identity, tasks, credits and in-progress input`, async () => {
    const f = fixture(); f.seed();
    if (failure === 'offline') f.fail();
    else if (failure === '503') f.enqueue(response(503, {detail:'unavailable'}));
    else if (failure === '403') f.enqueue(response(403, {detail:'generic forbidden'}));
    else if (failure === 'invalid JSON') f.enqueue(response(200, null, true));
    else if (failure === 'missing credits') f.enqueue(response(200, {user:user(1)}));
    else f.enqueue(response(200, {user:{}, credits:{balance:1, frozen:0}}));
    await f.hooks.loadMe();
    assertPreserved(f);
    assert.equal(f.element('#auth-connection-status').hidden, false);
    assert.equal(f.element('#auth-connection-retry').disabled, false);
  });
}
test('unknown initial identity stays unknown after failure, without cached login data', async () => {
  const f = fixture(); f.fail(); await f.hooks.loadMe();
  assert.equal(f.hooks.snapshot().user, null);
  assert.equal(f.hooks.snapshot().known, false);
  assert.equal(f.counters.modal, 0);
  assert.equal(f.counters.switches, 0);
});
test('timeout aborts the GET and preserves the workspace', async () => {
  const f = fixture(); f.seed(); f.pending({abortable:true});
  const pending = f.hooks.loadMe(); f.timeout(); await pending;
  assertPreserved(f);
  assert.equal(f.calls[0].options.signal.aborted, true);
  assert.equal(f.timers.size, 0);
});
test('manual retry recovers, updates credits, and does not close an open login form or change view', async () => {
  const f = fixture(); f.seed(); f.fail(); await f.hooks.loadMe();
  const version = f.hooks.snapshot().version;
  f.enqueue(response(200, account(1))); await f.hooks.retryAuthConnection();
  assert.equal(f.hooks.snapshot().credits.balance, 35);
  assert.equal(f.hooks.snapshot().version, version, 'same identity does not re-run setAuthed');
  assert.equal(f.element('#auth-connection-status').hidden, true);
  assert.equal(f.element('#auth-code').value, '123456');
  assert.equal(f.counters.modal, 0); assert.equal(f.counters.switches, 0); assert.equal(f.counters.jobs, 0);
});
test('a first successful confirmation fetches tasks but leaves the login form intact', async () => {
  const f = fixture(); f.enqueue(response(200, account(1))); await f.hooks.loadMe();
  assert.equal(f.hooks.snapshot().user.id, 1); assert.equal(f.counters.jobs, 1);
  assert.equal(f.counters.modal, 0); assert.equal(f.counters.switches, 0);
  assert.equal(f.element('#auth-code').value, '123456');
});
for (const invalid of ['401', 'disabled account']) {
  test(`${invalid} explicitly clears confirmed authentication`, async () => {
    const f = fixture(); f.seed();
    const body = account(1); body.user.status = 'disabled';
    f.enqueue(invalid === '401' ? response(401, {}) : response(200, body));
    await f.hooks.loadMe();
    assert.equal(f.hooks.snapshot().user, null); assert.equal(f.hooks.snapshot().credits, null);
    assert.equal(f.hooks.snapshot().known, true);
  });
}
for (const status of [200, 401]) {
  test(`logout cancels old refresh: late ${status} cannot restore or mutate logged-out state`, async () => {
    const f = fixture(); f.seed(); const old = f.pending(); const refresh = f.hooks.loadMe();
    f.enqueue(response(200, {ok:true})); await f.hooks.logout();
    const version = f.hooks.snapshot().version;
    old.resolve(response(status, account(1))); await refresh;
    assert.equal(f.hooks.snapshot().user, null); assert.equal(f.hooks.snapshot().version, version);
    assert.equal(f.calls[0].options.signal.aborted, true);
  });
  test(`old refresh ${status} cannot replace a newly logged-in user`, async () => {
    const f = fixture(); f.seed(); const old = f.pending(); const refresh = f.hooks.loadMe();
    f.hooks.setAuthed(user(2)); const version = f.hooks.snapshot().version;
    old.resolve(response(status, account(1))); await refresh;
    assert.equal(f.hooks.snapshot().user.id, 2); assert.equal(f.hooks.snapshot().version, version);
  });
}
test('starting phone authentication cancels an older refresh before its 401 can reset the form', async () => {
  const f = fixture(); const old = f.pending(); const refresh = f.hooks.loadMe();
  f.hooks.prepareLogin(); const login = f.pending(); const submitted = f.hooks.submitAuth();
  old.resolve(response(401, {})); await refresh;
  assert.equal(f.element('#auth-code').value, '123456'); assert.equal(f.counters.modal, 0);
  login.resolve(response(200, account(2))); await submitted;
  assert.equal(f.hooks.snapshot().user.id, 2);
});
test('manual retry plus repeated online events share one recovery GET and never trigger a POST', async () => {
  const f = fixture(); f.seed(); f.fail(); await f.hooks.loadMe();
  const pending = f.pending();
  const manual = f.hooks.retryAuthConnection();
  const online = f.hooks.recoverAuthConnection(); f.hooks.recoverAuthConnection();
  assert.equal(manual, online); assert.equal(f.calls.length, 2);
  pending.resolve(response(200, account(1))); await manual;
  f.advance(4000); f.hooks.recoverAuthConnection(); assert.equal(f.calls.length, 2);
  assert.ok(f.calls.every(call => !call.options.method || call.options.method === 'GET'));
});
test('failed logout stays logged in; only an explicit manual retry resubmits logout', async () => {
  const f = fixture(); f.seed(); f.enqueue(response(503, {})); await f.hooks.logout();
  assert.equal(f.hooks.snapshot().user.id, 1); assert.equal(f.hooks.snapshot().action, 'logout');
  assert.equal(f.counters.modal, 0); assert.equal(f.element('#logout-btn').disabled, false);
  f.hooks.recoverAuthConnection(); assert.equal(f.calls.length, 1);
  f.enqueue(response(200, {ok:true})); await f.hooks.retryAuthConnection();
  assert.equal(f.hooks.snapshot().user, null); assert.equal(f.calls.length, 2);
});
test('late API 401 from before a new login cannot clear the new identity', async () => {
  const f = fixture(); f.seed(); const old = f.pending(); const call = f.hooks.apiFetch('/api/jobs');
  f.hooks.setAuthed(user(2)); old.resolve(response(401, {}));
  await assert.rejects(call); assert.equal(f.hooks.snapshot().user.id, 2);
});
test('preview without the optional connection banner remains safe on failure', async () => {
  const f = fixture({banner:false}); f.fail(); await f.hooks.loadMe();
  assert.equal(f.hooks.snapshot().known, false);
});

test('a confirmed account switch closes the prior payment dialog and clears the prior ledger and plans', async () => {
  const f = fixture(); f.seed();
  f.enqueue(response(200, {enabled:true, purchased_plan_ids:['starter']}));
  await f.hooks.loadPaymentAvailability();
  f.element('#credit-ledger').innerHTML = 'previous account transactions';
  f.element('#credits-view').style.display = 'block';
  f.enqueue(response(200, account(2)));
  await f.hooks.loadMe();
  const state = f.hooks.snapshot();
  assert.equal(state.user.id, 2);
  assert.equal(state.credits.balance, 35);
  assert.equal(f.counters.paymentCloses, 1);
  assert.equal(f.element('#credit-ledger').innerHTML, '');
  assert.equal(state.purchased.length, 0);
  assert.equal(state.availablePlans.topups.length, 0);
  assert.equal(state.availablePlans.memberships.length, 0);
  assert.equal(f.counters.creditLoads, 1);
});

for (const outcome of ['late response', 'late error']) {
  test(`old payment availability ${outcome} cannot rewrite another account's purchase state`, async () => {
    const f = fixture(); f.seed();
    const old = f.pending();
    const reading = f.hooks.loadPaymentAvailability();
    f.hooks.setAuthed(user(2));
    f.enqueue(response(200, {enabled:true, purchased_plan_ids:['new-account-plan']}));
    await f.hooks.loadPaymentAvailability();
    if (outcome === 'late response') old.resolve(response(200, {enabled:false, purchased_plan_ids:['old-account-plan']}));
    else old.reject(new Error('Stale payment status error'));
    await reading;
    const state = f.hooks.snapshot();
    assert.equal(state.paymentsEnabled, true);
    assert.deepEqual(Array.from(state.purchased), ['new-account-plan']);
  });
}

test('a successful refresh of the same account preserves an open payment dialog and purchase state', async () => {
  const f = fixture(); f.seed();
  f.enqueue(response(200, {enabled:true, purchased_plan_ids:['starter']}));
  await f.hooks.loadPaymentAvailability();
  f.enqueue(response(200, account(1))); await f.hooks.loadMe();
  assert.equal(f.counters.paymentCloses, 0);
  assert.deepEqual(Array.from(f.hooks.snapshot().purchased), ['starter']);
  assert.equal(f.hooks.snapshot().credits.balance, 35);
});
