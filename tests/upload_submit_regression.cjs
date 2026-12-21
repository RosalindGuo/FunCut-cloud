// Exercise the shipped form submit handler with no real network or browser.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const {test} = require('node:test');

const source = fs.readFileSync(path.join(__dirname, '../static/app.js'), 'utf8');
const start = source.indexOf('$("#job-form").addEventListener("submit"');
const end = source.indexOf('\n});', start);
assert.ok(start >= 0 && end >= 0);
const code = source.slice(start, end + 4);

for (const scenario of ['valid', 'missing-control', 'bad-library']) {
  test(`upload form releases its pending state: ${scenario}`, async () => {
    let handler;
    const posts = [];
    const alerts = [];
    const button = {};
    const field = {value: '1', checked: false, files: []};
    const form = new Proxy({}, {
      get: (_, name) => scenario === 'missing-control' && name === 'source_audio' ? undefined : field,
    });
    const context = {
      currentUser: {id: 1},
      currentCredits: {balance: 100},
      authStateVersion: 1,
      jobSubmissionPending: false,
      draftLoading: false,
      orderedVideoFiles: [{name: 'sample.mp4'}],
      restoredDraft: null,
      FormData: class {
        constructor() { this.entries = []; }
        append(key, value) { this.entries.push([key, value]); }
      },
      concatTrimSettings: () => ({enabled: false, seconds: 2}),
      concatTrimIssue: () => '',
      estimateBilling: () => ({known: true, amount: 1, version: 'test'}),
      selectedBgmSource: () => scenario === 'bad-library' ? 'library' : 'none',
      currentBgmTrack: () => null,
      draftAttachment: () => null,
      currentMode: () => 'plot',
      isCurrentJobSubmission: (version, userId) => version === 1 && userId === 1,
      updateLaunchSummary: () => { button.disabled = context.jobSubmissionPending; },
      alert: message => alerts.push(message),
      apiFetch: async (url, options) => {
        posts.push({url, options});
        return {ok: true, json: async () => ({id: 'test'})};
      },
      watchJob() {},
      refreshJobList() {},
      observeJobCompletion() {},
      loadCreditsPanel() {},
      $: selector => selector === '#job-form'
        ? {addEventListener: (_, fn) => { handler = fn; }}
        : button,
    };
    vm.runInNewContext(code, context);
    await handler({preventDefault() {}, target: form});
    const valid = scenario === 'valid';
    assert.equal(posts.length, valid ? 1 : 0);
    assert.equal(alerts.length, valid ? 0 : 1);
    assert.equal(context.jobSubmissionPending, false);
    assert.equal(button.disabled, false);
    assert.equal(button.textContent, '开始生成');
    if (valid) {
      assert.equal(posts[0].url, '/api/jobs');
      assert.equal(posts[0].options.method, 'POST');
      const fields = new Map(posts[0].options.body.entries);
      assert.equal(fields.get('mode'), 'plot');
      assert.equal(fields.get('quoted_credits'), '1');
      assert.equal(fields.get('pricing_version'), 'test');
    }
  });
}
