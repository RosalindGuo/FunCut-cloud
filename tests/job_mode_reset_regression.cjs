// Run with: node tests/job_mode_reset_regression.cjs
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const {test} = require('node:test');

const source = fs.readFileSync(path.join(__dirname, '../static/app.js'), 'utf8');

function shippedFunction(name) {
  const start = source.search(new RegExp(`^(?:async )?function ${name}\\(`, 'm'));
  assert.ok(start >= 0, `${name} exists in app.js`);
  const tail = source.slice(start);
  const end = tail.search(/^\}/m);
  assert.ok(end >= 0, `${name} has a top-level closing brace`);
  return tail.slice(0, end + 1);
}

function shippedBlock(marker, endMarker) {
  const start = source.indexOf(marker);
  assert.ok(start >= 0, `${marker} exists in app.js`);
  const end = source.indexOf(endMarker, start);
  assert.ok(end >= 0, `${marker} has an end marker`);
  return source.slice(start, end + endMarker.length);
}

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
  return {promise, resolve, reject};
}

function response(body, status = 200) {
  return {ok: status >= 200 && status < 300, status, json: async () => body};
}

function fixture({creditsFail = false, auditEnabled = false} = {}) {
  const elements = new Map();
  const streams = [];
  const requests = [];
  const queue = [];
  const counters = {launch: 0, history: 0, credits: 0, creditUI: 0, confirmations: 0,
    formReset: 0, apply: [], alerts: [], restored: []};
  let selectedMode = 'plot';

  function element(selector) {
    if (!elements.has(selector)) {
      elements.set(selector, {
        textContent: '', innerHTML: '', value: '', checked: false, disabled: false,
        style: {}, dataset: {}, files: [], videos: [], scrollTop: 0,
        listeners: new Map(), classList: {toggle() {}, add() {}, remove() {}},
        addEventListener(type, handler) { this.listeners.set(type, handler); },
        querySelectorAll(query) { return query === 'video' ? this.videos : []; },
        replaceChildren() { this.innerHTML = ''; this.textContent = ''; this.videos = []; },
        removeAttribute(name) { delete this[name]; },
        focus() {},
        scrollIntoView() {},
      });
    }
    return elements.get(selector);
  }

  class FakeEventSource {
    constructor(url) { this.url = url; this.closeCount = 0; streams.push(this); }
    close() { this.closeCount++; }
    message(job) { this.onmessage?.({data: JSON.stringify(job)}); }
    error() { this.onerror?.(); }
  }

  const radios = ['plot', 'narration', 'beat', 'concat'].map(mode => element(`mode:${mode}`));
  const form = element('#job-form');
  const fields = [
    'videos', 'bgm', 'outro', 'dedupe_overlay', 'bgm_library_id', 'target_duration',
    'orientation', 'bgm_volume', 'voice_volume', 'source_audio', 'source_volume',
    'enable_asr', 'mask_enabled', 'mask_x', 'mask_y', 'mask_w', 'mask_h',
    'dedupe_enabled', 'dedupe_frame_sample', 'dedupe_mirror', 'dedupe_zoom',
    'dedupe_brightness', 'dedupe_contrast', 'dedupe_saturation', 'dedupe_effect',
    'overlay_enabled', 'overlay_x', 'overlay_y', 'overlay_w', 'overlay_h',
    'overlay_opacity', 'text_overlay_enabled', 'text_overlay_content',
    'text_overlay_x', 'text_overlay_y', 'text_overlay_size', 'text_overlay_opacity',
  ];
  for (const name of fields) {
    form[name] = element(`field:${name}`);
    form[name].value = '1';
  }
  form.reset = () => { counters.formReset++; };
  form.source_audio.value = 'original';
  form.source_audio.dataset.userSelected = 'true';
  form.target_duration.value = '90';
  form.orientation.value = 'landscape';
  form.text_overlay_content.value = 'Keep this caption';
  form.bgm_volume.value = '0.25';
  form.source_volume.value = '0.75';
  form.enable_safety_audit = element('#safety-audit-toggle');
  form.enable_safety_audit.checked = auditEnabled;
  element('#dedupe-toggle').checked = true;

  const materials = [{name: 'episode-2.mp4'}, {name: 'episode-1.mp4'}];
  const music = [{name: 'music.wav'}];
  const outro = [{name: 'outro.mp4'}];
  const overlay = [{name: 'overlay.png'}];
  form.videos.files = materials;
  form.bgm.files = music;
  form.outro.files = outro;
  form.dedupe_overlay.files = overlay;
  const history = [{id: 'kept-history', status: 'done'}];
  element('#job-list').innerHTML = 'Saved task history';

  const context = vm.createContext({
    console, Map, Set, Promise, AbortController, setTimeout, clearTimeout,
    document: {
      querySelector: element,
      querySelectorAll: selector => selector === 'input[name="mode"]' ? radios : [],
    },
    EventSource: FakeEventSource,
    FormData: class {
      constructor() { this.entries = []; }
      append(name, value) { this.entries.push([name, value]); }
    },
    MODE_COPY: Object.fromEntries(['plot', 'narration', 'beat', 'concat'].map(mode => [
      mode, {title: `${mode} title`, copy: `${mode} copy`, tags: [mode]},
    ])),
    PRICING_RULES: {},
    currentMode: () => selectedMode,
    selectedBgmSource: () => 'upload',
    currentBgmTrack: () => null,
    concatTrimSettings: () => ({enabled: false, seconds: 2}),
    concatTrimIssue: () => '',
    estimateBilling: () => ({known: true, amount: 5, version: 'test'}),
    billingErrorMessage: (_, fallback) => fallback || 'Test request failed',
    escapeHtml: value => String(value),
    alert: message => counters.alerts.push(message),
    updateSourceAudio() {
      counters.apply.push({mode: selectedMode, result: element('#result-area').innerHTML});
    },
    updateConcatTrimControls() {}, updateBillingPreview() {}, updateSubtitlePreview() {}, updateNarrationSpeedControl() {},
    applyBgmRecommendation() {}, syncFeatureToggleRows() {},
    draftAttachment() { return null; },
    jobTitle(job) { return job.name || job.id; },
    statusClass(status) { return status; },
    statusText(status) { return status; },
    jobCancelAction() { return ''; },
    observeJobCompletion() {},
    updateTaskRecord() {},
    applyRestoredDraft(draft) { counters.restored.push(draft); },
    updateCreditUI() { counters.creditUI++; },
    updateLaunchSummary() {
      counters.launch++;
      const state = context.hooks.snapshot();
      element('#submit-btn').disabled = state.pending || state.restoring;
    },
    switchWorkspaceView(view, target) {
      assert.equal(view, 'create');
      assert.ok(['progress-card', 'create-card'].includes(target));
      context.hooks.setRightRailView(target === 'progress-card' ? 'progress' : 'overview');
    },
    renderStages(job) {
      element('#stage-list').innerHTML = job ? `${job.id}:${job.status}` : 'Waiting for task data';
      element('#job-summary').style.display = job ? '' : 'none';
      element('#job-summary').innerHTML = job ? `${job.id} summary` : '';
    },
    loadCreditsPanel() {
      counters.credits++;
      return creditsFail ? Promise.reject(new Error('Test credits refresh failure')) : Promise.resolve();
    },
    refreshJobList() { counters.history++; },
    apiFetch(url, options = {}) {
      requests.push({url, options});
      assert.ok(queue.length, `Unexpected request: ${url}`);
      return queue.shift()();
    },
    fetch() { throw new Error('Real network access is forbidden in this regression'); },
    openAuthModal() { throw new Error('Unexpected login flow'); },
    openCreditsPage() { throw new Error('Unexpected credit purchase flow'); },
  });

  const names = ['setRightRailView', 'applyMode', 'updateSafetyAuditControl', 'isCurrentJobSubmission', 'resetFinishedJobView',
    'handleCreationModeChange', 'clearJobProgress', 'watchJob', 'updateWatchedJob', 'renderResult',
    'restoreFailedDraft', 'isActiveJob'];
  const declarations = source.slice(0, source.indexOf('const PRICING_RULES'));
  const modeBinding = shippedBlock(
    `for (const radio of document.querySelectorAll('input[name="mode"]')) {`, '\n}');
  const submitBinding = shippedBlock('$("#job-form").addEventListener("submit"', '\n});');
  vm.runInContext(declarations + '\n' + names.map(shippedFunction).join('\n') + '\n'
    + modeBinding + '\n' + submitBinding + `
    globalThis.hooks = {
      watchJob, resetFinishedJobView, restoreFailedDraft, setRightRailView, isCurrentJobSubmission,
      seed(state, materials, history) {
        evtSource = state.source;
        displayedJobStatus = state.displayed ?? null;
        viewedJobId = 'old-task';
        jobSubmissionPending = state.pending ?? false;
        currentUser = {id: 'test-user'};
        currentCredits = {balance: 100};
        orderedVideoFiles = materials;
        videoMetadata.set('kept-metadata', {duration: 15, status: 'ready'});
        allJobs = history;
      },
      changeIdentity(id) {
        authStateVersion++;
        currentUser = id == null ? null : {id};
        currentCredits = id == null ? null : {balance: 777};
        if (id == null) {
          const previous = evtSource;
          evtSource = null;
          previous?.close();
          displayedJobStatus = null;
          viewedJobId = null;
        }
      },
      advanceAuthVersion() { authStateVersion++; },
      snapshot() {
        return {source: evtSource, viewed: viewedJobId, displayed: displayedJobStatus,
          active: displayedJobStatus && isActiveJob({status: displayedJobStatus}) ? displayedJobStatus : null,
          pending: jobSubmissionPending, restoring: draftLoading, materials: orderedVideoFiles,
          metadata: videoMetadata, history: allJobs, authVersion: authStateVersion,
          userId: currentUser?.id ?? null, credits: currentCredits};
      },
    };
  `, context);

  function seed({displayed = 'done', active = null, pending = false} = {}) {
    const oldSource = new FakeEventSource('/old-task/events');
    const oldVideo = {
      pauses: 0, loads: 0, removed: [],
      pause() { this.pauses++; },
      removeAttribute(name) { this.removed.push(name); },
      load() { this.loads++; },
    };
    context.hooks.seed({source: oldSource,
      displayed: ['queued', 'running'].includes(active) ? active : displayed,
      pending: pending || active === 'uploading'}, materials, history);
    context.hooks.setRightRailView('progress');
    element('#job-id').textContent = 'old-task';
    element('#job-summary').innerHTML = 'Old task summary';
    element('#job-summary').style.display = '';
    element('#stage-list').innerHTML = 'Old task stages';
    element('#result-area').innerHTML = 'Old task result';
    element('#result-area').videos = [oldVideo];
    element('#progress-card').scrollTop = 280;
    return {oldSource, oldVideo};
  }

  return {
    hooks: context.hooks, element, form, materials, music, outro, overlay, history,
    streams, requests, counters, seed, auditEnabled,
    changeMode(mode) {
      selectedMode = mode;
      return radios[['plot', 'narration', 'beat', 'concat'].indexOf(mode)].listeners.get('change')();
    },
    submit() { return form.listeners.get('submit')({preventDefault() {}, target: form}); },
    pendingRequest() {
      const pending = deferred();
      queue.push(() => pending.promise);
      return pending;
    },
    enqueue(body, status) { queue.push(() => Promise.resolve(response(body, status))); },
    enqueueResponse(reply) { queue.push(() => Promise.resolve(reply)); },
  };
}

function assertInputsPreserved(f) {
  const state = f.hooks.snapshot();
  assert.equal(state.materials, f.materials);
  assert.equal(f.form.videos.files, f.materials);
  assert.equal(f.form.bgm.files, f.music);
  assert.equal(f.form.outro.files, f.outro);
  assert.equal(f.form.dedupe_overlay.files, f.overlay);
  assert.equal(state.metadata.get('kept-metadata').duration, 15);
  assert.equal(state.history, f.history);
  assert.equal(f.element('#job-list').innerHTML, 'Saved task history');
  assert.equal(f.form.target_duration.value, '90');
  assert.equal(f.form.orientation.value, 'landscape');
  assert.equal(f.form.source_audio.value, 'original');
  assert.equal(f.form.bgm_volume.value, '0.25');
  assert.equal(f.form.source_volume.value, '0.75');
  assert.equal(f.form.enable_safety_audit.checked, f.auditEnabled);
  assert.equal(f.form.text_overlay_content.value, 'Keep this caption');
  assert.equal(f.counters.formReset, 0);
}

function assertOldResultPreserved(f, previous) {
  assert.equal(f.element('#job-id').textContent, 'old-task');
  assert.equal(f.element('#result-area').innerHTML, 'Old task result');
  assert.equal(f.element('#job-summary').innerHTML, 'Old task summary');
  assert.equal(f.element('#stage-list').innerHTML, 'Old task stages');
  assert.equal(f.element('#progress-card').scrollTop, 280);
  assert.equal(f.element('.side-stack').dataset.view, 'progress');
  assert.equal(previous.oldSource.closeCount, 0);
  assert.equal(previous.oldVideo.pauses, 0);
  assertInputsPreserved(f);
}

for (const status of ['done', 'failed']) {
  for (const mode of ['plot', 'narration', 'beat', 'concat']) {
    test(`${status} result resets before switching to ${mode}, preserving media and input`, () => {
      const f = fixture();
      const previous = f.seed({displayed: status});
      f.changeMode(mode);
      assert.equal(f.hooks.snapshot().source, null);
      assert.equal(f.hooks.snapshot().displayed, null);
      assert.equal(previous.oldSource.closeCount, 1);
      assert.equal(previous.oldVideo.pauses, 1);
      assert.equal(previous.oldVideo.loads, 1);
      assert.deepEqual(previous.oldVideo.removed, ['src']);
      for (const selector of ['#job-id', '#job-summary', '#stage-list', '#result-area']) {
        assert.equal(f.element(selector).textContent, '');
        assert.equal(f.element(selector).innerHTML, '');
      }
      assert.equal(f.element('#job-summary').style.display, 'none');
      assert.equal(f.element('.side-stack').dataset.view, 'overview');
      assert.equal(f.element('#progress-card').style.display, 'none');
      assert.equal(f.element('#launch-card').style.display, '');
      assert.deepEqual(f.counters.apply, [{mode, result: ''}]);
      assert.ok(f.counters.launch > 0);
      assert.equal(f.counters.history, 0);
      assert.equal(f.counters.credits, 0);
      assertInputsPreserved(f);
    });
  }
}

for (const active of ['uploading', 'queued', 'running']) {
  test(`${active} task protects a previous result during a mode change`, () => {
    const f = fixture();
    const previous = f.seed({displayed: 'done', active});
    f.changeMode('narration');
    assertOldResultPreserved(f, previous);
    if (active === 'uploading') assert.equal(f.hooks.snapshot().pending, true);
    else assert.equal(f.hooks.snapshot().active, active);
    assert.equal(f.element('#create-card').dataset.mode, 'narration');
  });
}

test('an explicitly selected safety audit survives result reset and a mode change', () => {
  const f = fixture({auditEnabled: true});
  f.seed();
  f.changeMode('concat');
  assertInputsPreserved(f);
  assert.equal(f.element('#safety-audit-state').textContent, '已开启');
});

for (const displayed of [null, 'queued', 'running']) {
  test(`a ${displayed} displayed status is never cleared as a finished result`, () => {
    const f = fixture();
    const previous = f.seed({displayed});
    f.changeMode('beat');
    assertOldResultPreserved(f, previous);
    assert.equal(f.hooks.snapshot().displayed, displayed);
  });
}

test('watching another task protects the progress view before its first SSE packet', () => {
  const f = fixture();
  const previous = f.seed();
  f.hooks.watchJob('waiting-task');
  assert.equal(previous.oldVideo.pauses, 1);
  assert.equal(previous.oldVideo.loads, 1);
  assert.deepEqual(previous.oldVideo.removed, ['src']);
  const stream = f.streams.at(-1);
  f.changeMode('concat');
  assert.equal(f.hooks.snapshot().displayed, null);
  assert.equal(f.hooks.snapshot().source, stream);
  assert.equal(stream.closeCount, 0);
  assert.equal(f.element('#job-id').textContent, '任务编号 waiting-task');
  assert.equal(f.element('#stage-list').innerHTML, 'Waiting for task data');
  assert.equal(f.element('.side-stack').dataset.view, 'progress');
  assertInputsPreserved(f);
});

test('late messages and errors from a replaced SSE cannot rewrite or close the new stream', () => {
  const f = fixture();
  f.seed();
  f.hooks.watchJob('task-a');
  const old = f.streams.at(-1);
  old.message({id: 'task-a', status: 'running'});
  f.hooks.watchJob('task-b');
  const current = f.streams.at(-1);
  current.message({id: 'task-b', status: 'running'});
  const launches = f.counters.launch;
  old.message({id: 'task-a', status: 'done', artifacts: {final: 'old.mp4'}});
  old.error();
  assert.equal(f.hooks.snapshot().source, current);
  assert.equal(current.closeCount, 0);
  assert.equal(old.closeCount, 1);
  assert.equal(f.element('#job-id').textContent, '任务编号 task-b');
  assert.equal(f.element('#stage-list').innerHTML, 'task-b:running');
  assert.equal(f.element('#result-area').innerHTML, '');
  assert.equal(f.counters.launch, launches);
  assert.equal(f.counters.history, 0);
  assert.equal(f.counters.credits, 0);
});

for (const status of ['done', 'failed']) {
  test(`the current SSE completes ${status}, and old callbacks remain harmless after reset`, async () => {
    const f = fixture({creditsFail: true});
    f.seed();
    f.hooks.watchJob('new-task');
    const stream = f.streams.at(-1);
    stream.message({id: 'new-task', status: 'running'});
    f.changeMode('beat');
    assert.equal(stream.closeCount, 0);
    assert.equal(f.element('#stage-list').innerHTML, 'new-task:running');
    stream.message({id: 'new-task', status, artifacts: {final: 'new.mp4'}});
    assert.equal(f.hooks.snapshot().active, null);
    assert.equal(f.hooks.snapshot().displayed, status);
    assert.equal(f.hooks.snapshot().source, null);
    assert.equal(stream.closeCount, 1);
    assert.equal(f.counters.history, 1);
    assert.equal(f.counters.credits, 1);
    assert.match(f.element('#result-area').innerHTML,
      status === 'done' ? /\/api\/jobs\/new-task\/download/ : /data-retry-job="new-task"/);
    f.changeMode('concat');
    stream.message({id: 'new-task', status: 'failed', artifacts: {}});
    stream.error();
    assert.equal(f.element('#result-area').innerHTML, '');
    assert.equal(f.element('#stage-list').innerHTML, '');
    assert.equal(f.element('.side-stack').dataset.view, 'overview');
    assert.equal(f.counters.history, 1);
    assert.equal(f.counters.credits, 1);
    assertInputsPreserved(f);
    await Promise.resolve();
  });
}

for (const succeeds of [true, false]) {
  test(`a pending upload preserves the displayed result and handles ${succeeds ? 'acceptance' : 'failure'}`, async () => {
    const f = fixture();
    const previous = f.seed();
    const request = f.pendingRequest();
    const submitted = f.submit();
    assert.equal(f.hooks.snapshot().pending, true);
    f.changeMode('narration');
    assertOldResultPreserved(f, previous);
    await f.submit();
    assert.equal(f.requests.length, 1, 'repeated submit is ignored while uploading');
    if (succeeds) request.resolve(response({id: 'uploaded-task'}));
    else request.reject(new Error('Test upload failure'));
    await submitted;
    assert.equal(f.hooks.snapshot().pending, false);
    if (succeeds) {
      assert.equal(f.hooks.snapshot().viewed, 'uploaded-task');
      assert.equal(f.element('#job-id').textContent, '任务编号 uploaded-task');
      f.streams.at(-1).message({id: 'uploaded-task', status: 'queued'});
      assert.equal(f.hooks.snapshot().active, 'queued');
    } else {
      assert.equal(f.hooks.snapshot().active, null);
      assert.equal(f.hooks.snapshot().displayed, 'done');
      f.changeMode('beat');
      assert.equal(f.element('#result-area').innerHTML, '');
    }
    assertInputsPreserved(f);
  });
}

test('restoring a failed draft uses one GET and leaves generation to an explicit submit', async () => {
  const f = fixture();
  const previous = f.seed({displayed: 'failed'});
  const reading = f.pendingRequest();
  const button = f.element('retry-button');
  button.textContent = '恢复草稿';
  const restoring = f.hooks.restoreFailedDraft('old-task', button);
  assert.equal(f.hooks.snapshot().restoring, true);
  assert.equal(f.hooks.snapshot().pending, false);
  assertOldResultPreserved(f, previous);
  await f.submit();
  await f.hooks.restoreFailedDraft('old-task', button);
  assert.equal(f.requests.length, 1, 'restore and submit are ignored while draft loading is pending');
  assert.equal(f.requests[0].url, '/api/jobs/old-task/draft');
  assert.equal(f.requests[0].options.method, undefined);
  const draft = {id: 'old-task', options: {input_duration_seconds: 60}, attachments: {}, videos: []};
  reading.resolve(response(draft));
  await restoring;
  assert.equal(f.hooks.snapshot().restoring, false);
  assert.equal(f.hooks.snapshot().viewed, null);
  assert.equal(f.element('.side-stack').dataset.view, 'overview');
  assert.equal(f.requests.length, 1);
  assert.deepEqual(f.counters.restored, [draft]);
  assert.equal(button.disabled, false);
  assert.equal(button.textContent, '恢复草稿');
});

for (const reason of ['network failure', 'HTTP failure']) {
  test(`draft restore ${reason} releases the pending guard so a finished result can be reset`, async () => {
    const f = fixture();
    const previous = f.seed({displayed: 'failed'});
    const reading = f.pendingRequest();
    const button = f.element('retry-button');
    button.textContent = '恢复草稿';
    const restoring = f.hooks.restoreFailedDraft('old-task', button);
    assertOldResultPreserved(f, previous);
    if (reason === 'network failure') reading.reject(new Error('Test restore failure'));
    else reading.resolve(response({detail: 'Test restore failure'}, 503));
    await restoring;
    assert.equal(f.hooks.snapshot().restoring, false);
    assert.equal(button.disabled, false);
    assert.equal(button.textContent, '恢复草稿');
    assert.equal(f.counters.alerts.length, 1);
    f.changeMode('beat');
    assert.equal(f.element('#result-area').innerHTML, '');
    assert.equal(f.element('.side-stack').dataset.view, 'overview');
    assertInputsPreserved(f);
  });
}

function visibleState(f) {
  const state = f.hooks.snapshot();
  return {
    source: state.source, active: state.active, displayed: state.displayed,
    userId: state.userId, balance: state.credits?.balance ?? null,
    jobId: f.element('#job-id').textContent,
    stages: f.element('#stage-list').innerHTML,
    result: f.element('#result-area').innerHTML,
    creditUI: f.counters.creditUI, history: f.counters.history,
    confirmations: f.counters.confirmations, alerts: f.counters.alerts.length,
  };
}

function replaceIdentity(f, userId) {
  f.hooks.changeIdentity(userId);
  if (userId == null) {
    f.element('#job-id').textContent = '';
    f.element('#stage-list').innerHTML = '';
    f.element('#result-area').innerHTML = 'Logged-out workspace';
    f.hooks.setRightRailView('overview');
  } else {
    f.hooks.watchJob('current-account-task');
    f.streams.at(-1).message({id: 'current-account-task', status: 'running'});
  }
}

test('submission ownership requires the same authentication version and current account', () => {
  const f = fixture();
  f.seed();
  const initial = f.hooks.snapshot();
  assert.equal(f.hooks.isCurrentJobSubmission(initial.authVersion, initial.userId), true);
  assert.equal(f.hooks.isCurrentJobSubmission(initial.authVersion, 'other-user'), false);
  f.hooks.advanceAuthVersion();
  assert.equal(f.hooks.isCurrentJobSubmission(initial.authVersion, initial.userId), false);
  f.hooks.changeIdentity(null);
  assert.equal(f.hooks.isCurrentJobSubmission(f.hooks.snapshot().authVersion, null), false);
});

test('an old done event during upload cannot release mode-reset or duplicate-submit protection', async () => {
  const f = fixture();
  f.seed();
  const uploading = f.pendingRequest();
  const submitted = f.submit();
  assert.equal(f.hooks.snapshot().pending, true);
  f.hooks.watchJob('historical-task');
  f.streams.at(-1).message({id: 'historical-task', status: 'done', artifacts: {final: 'old.mp4'}});
  assert.equal(f.hooks.snapshot().active, null);
  assert.equal(f.hooks.snapshot().pending, true);
  const before = visibleState(f);
  f.changeMode('narration');
  await f.submit();
  assert.deepEqual(visibleState(f), before);
  assert.equal(f.requests.length, 1);
  uploading.resolve(response({id: 'accepted-upload'}));
  await submitted;
  assert.equal(f.hooks.snapshot().pending, false);
  assert.equal(f.hooks.snapshot().viewed, 'accepted-upload');
  assert.equal(f.element('#job-id').textContent, '任务编号 accepted-upload');
  assertInputsPreserved(f);
});

for (const userId of [null, 'other-user']) {
  for (const outcome of ['200', 'exception']) {
    test(`late upload ${outcome} after ${userId == null ? 'logout' : 'account change'} cannot refill the workspace`, async () => {
      const f = fixture();
      f.seed();
      const uploading = f.pendingRequest();
      const submitted = f.submit();
      replaceIdentity(f, userId);
      const before = visibleState(f);
      if (outcome === '200') uploading.resolve(response({id: 'stale-upload', credits: {balance: 1}}));
      else uploading.reject(new Error('Stale upload exception'));
      await submitted;
      assert.deepEqual(visibleState(f), before);
      assert.equal(f.hooks.snapshot().pending, false);
      assert.equal(before.source?.closeCount ?? 0, 0);
      assert.equal(f.requests.length, 1);
    });
  }
}

test('upload ownership is checked again after a delayed JSON body', async () => {
  const f = fixture();
  f.seed();
  const body = deferred();
  f.enqueueResponse({ok: true, status: 200, json: () => body.promise});
  const submitted = f.submit();
  await new Promise(resolve => setImmediate(resolve));
  replaceIdentity(f, 'other-user');
  const before = visibleState(f);
  body.resolve({id: 'stale-body-task', credits: {balance: 1}});
  await submitted;
  assert.deepEqual(visibleState(f), before);
  assert.equal(f.hooks.snapshot().pending, false);
});

test('a changed authentication version releases stale uploading state and preserves a watched running task', async () => {
  for (const watchingRunningTask of [false, true]) {
    const f = fixture();
    f.seed();
    const uploading = f.pendingRequest();
    const submitted = f.submit();
    const owner = f.hooks.snapshot();
    f.hooks.advanceAuthVersion();
    assert.equal(f.hooks.snapshot().userId, owner.userId);
    assert.equal(f.hooks.isCurrentJobSubmission(owner.authVersion, owner.userId), false);
    if (watchingRunningTask) {
      f.hooks.watchJob('watched-running-task');
      f.streams.at(-1).message({id: 'watched-running-task', status: 'running'});
    }
    const before = visibleState(f);
    uploading.resolve(response({id: 'stale-version-task', credits: {balance: 1}}));
    await submitted;
    assert.deepEqual(visibleState(f), {
      ...before, active: watchingRunningTask ? 'running' : null,
    });
    assert.equal(f.hooks.snapshot().pending, false);
    assert.equal(f.requests.length, 1);
    assert.equal(before.source.closeCount, 0);
  }
});

for (const userId of [null, 'other-user']) {
  for (const outcome of ['response', 'exception']) {
      test(`late draft GET ${outcome} after ${userId == null ? 'logout' : 'account change'} has no side effects`, async () => {
        const f = fixture();
        f.seed({displayed: 'failed'});
        const pending = f.pendingRequest();
        const button = f.element('retry-button');
        button.textContent = 'Retry this task';
        const restoring = f.hooks.restoreFailedDraft('old-task', button);
        await new Promise(resolve => setImmediate(resolve));
        const requestCount = f.requests.length;
        assert.equal(requestCount, 1);
        replaceIdentity(f, userId);
        const before = visibleState(f);
        if (outcome === 'exception') {
          pending.reject(new Error('Stale draft exception'));
        } else {
          pending.resolve(response({options: {input_duration_seconds: 60}}));
        }
        await restoring;
        assert.deepEqual(visibleState(f), before);
        assert.equal(f.requests.length, requestCount, 'a stale request cannot create a follow-up POST');
        assert.equal(f.hooks.snapshot().restoring, false);
        assert.equal(f.counters.restored.length, 0);
        assert.equal(before.source?.closeCount ?? 0, 0);
      });
  }
}
