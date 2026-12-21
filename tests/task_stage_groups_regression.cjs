// Run with: node tests/task_stage_groups_regression.cjs
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const {test} = require('node:test');

const source = fs.readFileSync(path.join(__dirname, '../static/app.js'), 'utf8');
const names = ['userStageGroups', 'aggregateUserStage', 'userFriendlyStageMessage',
  'stageDurationText', 'formatDuration', 'statusText', 'visibleStageNames'];

function shippedFunction(name) {
  const start = source.search(new RegExp(`^(?:async )?function ${name}\\(`, 'm'));
  assert.ok(start >= 0, `${name} exists in app.js`);
  const tail = source.slice(start);
  const end = tail.search(/^\}/m);
  assert.ok(end >= 0, `${name} has a top-level closing brace`);
  return tail.slice(0, end + 1);
}

class FixedDate extends Date {
  static now() { return Date.parse('2026-12-02T18:03:06Z'); }
}

const context = vm.createContext({Date: FixedDate});
vm.runInContext(names.map(shippedFunction).join('\n')
  + `\nglobalThis.hooks = {${names.join(',')}};`, context);
const hooks = context.hooks;

const modeTitles = {
  plot: ['素材分析', '剧情筛选', '剪辑生成', '视频合成', '内容安全审核'],
  narration: ['素材分析', '剧情理解', '解说生成', '视频合成', '内容安全审核'],
  beat: ['素材分析', '节奏分析', '剪辑生成', '视频合成', '内容安全审核'],
  concat: ['素材分析', '拼接方案', '视频合成', '内容安全审核'],
};

// Completed beat-mode timings come from the user's task. Other stages use synthetic timings.
const durations = {
  probe: 0.3, audio_prep: 1.08, separate: 7.1, subtitles: 11.2,
  highlights: 44.78, beats: 3.24, safety_audit: 186.1,
  plot_analysis: 13.4, narration_script: 17.6, tts: 19.8,
  script: 26.62, render: 36.18,
};

function completedJob(mode, options = {}) {
  const settings = {mode, keep_vocals: false, enable_safety_audit: true,
    enable_asr: mode === 'plot' || mode === 'narration', ...options};
  const stages = Object.fromEntries(Object.entries(durations).map(([name, seconds]) => [
    name, {status: 'done', progress: 100, duration_seconds: seconds},
  ]));
  const unused = [];
  if (!settings.keep_vocals) unused.push('separate');
  if (mode !== 'beat') unused.push('highlights', 'beats');
  if (mode !== 'plot' && !settings.enable_asr) unused.push('subtitles');
  if (mode !== 'plot' && mode !== 'narration') unused.push('plot_analysis');
  if (mode !== 'narration') unused.push('narration_script', 'tts');
  if (mode === 'concat') unused.push('audio_prep', 'subtitles');
  for (const name of unused) stages[name] = {status: 'skipped', duration_seconds: 0};
  return {status: 'done', options: settings, stages};
}

function groups(job) {
  const original = JSON.stringify(job);
  const result = JSON.parse(JSON.stringify(hooks.userStageGroups(job)));
  assert.equal(JSON.stringify(job), original, 'display grouping preserves recorded task evidence');
  assert.equal(result.filter(group => group.title === '内容安全审核').length, 1);
  return result;
}

function auditGroup(job) {
  return groups(job).find(group => group.title === '内容安全审核');
}

for (const mode of Object.keys(modeTitles)) {
  test(`${mode} displays content safety once as the last display row`, () => {
    const job = completedJob(mode);
    assert.deepEqual(groups(job).map(group => group.title), modeTitles[mode]);
  });

  test(`${mode} material and other stage timings do not include content safety`, () => {
    const job = completedJob(mode, {keep_vocals: true});
    const before = groups(job);
    job.stages.safety_audit.duration_seconds = 901;
    const after = groups(job);
    const otherStages = list => list.filter(group => group.title !== '内容安全审核');
    assert.deepEqual(otherStages(after), otherStages(before));
    assert.equal(before.find(group => group.title === '内容安全审核').elapsed, '3分6秒');
    assert.equal(after.find(group => group.title === '内容安全审核').elapsed, '15分1秒');
    const materialNames = mode === 'concat' ? ['probe', 'separate']
      : mode === 'beat' ? ['probe', 'audio_prep', 'separate']
      : ['probe', 'audio_prep', 'subtitles', 'separate'];
    const materialSeconds = materialNames.reduce((total, name) => total + durations[name], 0);
    assert.equal(before[0].elapsed, hooks.formatDuration(materialSeconds));
  });

  for (const status of ['pending', 'running', 'done', 'failed', 'skipped']) {
    test(`${mode} enabled content safety retains its ${status} state`, () => {
      const job = completedJob(mode);
      job.status = status === 'failed' ? 'failed' : 'running';
      job.stages.safety_audit = {status, progress: 42,
        duration_seconds: ['running', 'done', 'failed'].includes(status) ? 186.1 : 0};
      const audit = auditGroup(job);
      assert.equal(audit.status, status);
      if (status === 'running') {
        assert.equal(audit.message, '正在检测敏感画面');
        assert.equal(audit.progress, 42);
      }
      if (status === 'failed') assert.equal(audit.message, '内容安全审核未完成');
      assert.equal(audit.elapsed, ['running', 'done', 'failed'].includes(status) ? '3分6秒' : '');
    });
  }

  for (const state of ['pending', 'missing']) {
    for (const jobStatus of ['queued', 'running', 'done']) {
      test(`${mode} ${jobStatus} task with unchecked audit and ${state} evidence displays skipped`, () => {
        const job = completedJob(mode, {enable_safety_audit: false});
        job.status = jobStatus;
        if (state === 'missing') delete job.stages.safety_audit;
        else job.stages.safety_audit = {status: 'pending'};
        const rows = groups(job);
        const audit = rows.at(-1);
        assert.equal(audit.title, '内容安全审核');
        assert.equal(audit.status, 'skipped');
        assert.equal(audit.message, '未开启敏感内容检测');
        assert.equal(audit.elapsed, '');
        assert.equal(audit.progress, 0);
      });
    }
  }

  for (const status of ['running', 'done', 'failed']) {
    test(`${mode} disabled option preserves recorded ${status} content safety evidence`, () => {
      const job = completedJob(mode, {enable_safety_audit: false});
      job.status = status === 'failed' ? 'failed' : 'running';
      job.stages.safety_audit = {status, duration_seconds: 186.1, progress: 42};
      const audit = auditGroup(job);
      assert.equal(audit.status, status);
      assert.equal(audit.elapsed, '3分6秒');
      assert.notEqual(audit.message, '未开启敏感内容检测');
    });
  }

  for (const auditStatus of ['done', 'skipped']) {
    test(`${mode} failure before content safety preserves its recorded ${auditStatus} state`, () => {
      const job = completedJob(mode, {enable_safety_audit: auditStatus === 'done'});
      job.status = 'failed';
      job.stages.probe = {status: 'failed', duration_seconds: 0.3};
      job.stages.safety_audit = {status: auditStatus, duration_seconds: auditStatus === 'done' ? 186.1 : 0};
      assert.equal(auditGroup(job).status, auditStatus);
    });
  }

  test(`${mode} content safety failure leaves later pending stages waiting for resubmission`, () => {
    const job = completedJob(mode);
    job.status = 'failed';
    job.stages.safety_audit = {status: 'failed', duration_seconds: 186.1};
    for (const name of ['plot_analysis', 'narration_script', 'tts', 'script', 'render']) {
      if (job.stages[name].status !== 'skipped') job.stages[name] = {status: 'pending'};
    }
    const rows = groups(job);
    assert.equal(rows.at(-1).status, 'failed');
    const downstream = rows.filter(row => ['剧情筛选', '剧情理解', '解说生成', '剪辑生成', '拼接方案', '视频合成'].includes(row.title));
    assert.ok(downstream.length > 0);
    for (const row of downstream) {
      assert.equal(row.status, 'pending');
      assert.equal(row.message, '等待重新提交');
      assert.equal(row.progress, 0);
      assert.equal(row.elapsed, '');
    }
  });
}

test('completed beat-mode timing fixture separates preparation, rhythm, safety, script and render', () => {
  const rows = groups(completedJob('beat', {enable_asr: false}));
  assert.equal(rows.length, 5);
  assert.deepEqual(rows.map(group => group.elapsed), ['1秒', '48秒', '27秒', '36秒', '3分6秒']);
  assert.ok(rows.every(group => group.status === 'done'));
});

test('plot subtitle recognition remains material analysis while safety displays last', () => {
  const job = completedJob('plot');
  job.status = 'running';
  job.stages.subtitles = {status: 'running', progress: 55, duration_seconds: 8};
  job.stages.safety_audit = {status: 'pending'};
  job.stages.plot_analysis = {status: 'pending'};
  const rows = groups(job);
  assert.equal(rows[0].title, '素材分析');
  assert.equal(rows[0].status, 'running');
  assert.equal(rows[0].message, '正在识别素材内容');
  assert.equal(rows[1].title, '剧情筛选');
  assert.equal(rows[1].status, 'pending');
  assert.equal(rows.at(-1).title, '内容安全审核');
  assert.equal(rows.at(-1).status, 'pending');
});

test('beat optional ASR stays after rhythm and content safety displays last', () => {
  const rows = groups(completedJob('beat', {enable_asr: true}));
  assert.deepEqual(rows.map(group => group.title), [
    '素材分析', '节奏分析', '字幕识别', '剪辑生成', '视频合成', '内容安全审核',
  ]);
  assert.equal(rows[0].elapsed, '1秒');
  assert.equal(rows[1].elapsed, '48秒');
  assert.equal(rows[2].elapsed, '11秒');
  assert.equal(rows.at(-1).elapsed, '3分6秒');
});

test('beat ASR failure preserves completed rhythm and leaves content safety pending', () => {
  const job = completedJob('beat', {enable_asr: true});
  job.status = 'failed';
  job.stages.subtitles = {status: 'failed', duration_seconds: 8};
  for (const name of ['safety_audit', 'script', 'render']) job.stages[name] = {status: 'pending'};
  const rows = groups(job);
  assert.equal(rows[1].status, 'done');
  assert.equal(rows[1].elapsed, '48秒');
  assert.equal(rows[2].status, 'failed');
  assert.equal(rows.at(-1).status, 'pending');
  assert.equal(rows.at(-1).elapsed, '');
});

test('content safety running duration uses its own clock and skipped has a distinct label', () => {
  const job = completedJob('beat');
  job.status = 'running';
  job.stages.safety_audit = {status: 'running', started_at: '2026-12-02 18:00:00Z', progress: 63};
  const audit = auditGroup(job);
  assert.equal(audit.elapsed, '3分6秒');
  assert.equal(audit.progress, 63);
  assert.equal(hooks.statusText('skipped'), '跳过');
  assert.notEqual(hooks.statusText('skipped'), hooks.statusText('pending'));
});

test('aggregate preserves a recorded skipped stage while missing enabled evidence remains pending', () => {
  const group = {title: '内容安全审核', stages: ['safety_audit'],
    idle: '等待内容安全审核', running: '正在检测敏感画面'};
  assert.equal(hooks.aggregateUserStage({stages: {safety_audit: {status: 'skipped'}}}, group).status, 'skipped');
  assert.equal(hooks.aggregateUserStage({stages: {}}, group).status, 'pending');
});

for (const mode of Object.keys(modeTitles)) {
  for (const enabled of [false, true]) {
    test(`${mode} raw display names include content safety once at the end when enabled=${enabled}`, () => {
      const job = completedJob(mode, {enable_safety_audit: enabled});
      const displayed = Array.from(hooks.visibleStageNames(job));
      assert.equal(displayed.at(-1), 'safety_audit');
      assert.equal(displayed.filter(name => name === 'safety_audit').length, 1);
    });
  }

  for (const status of ['running', 'failed']) {
    test(`${mode} earlier failure preserves recorded audit ${status}, duration and message`, () => {
      const job = completedJob(mode, {enable_safety_audit: false});
      job.status = 'failed';
      job.stages.probe = {status: 'failed', duration_seconds: 0.3};
      job.stages.safety_audit = {status, progress: 42, duration_seconds: 186.1,
        message: '自动重试，保留历史审核信息'};
      const audit = groups(job).at(-1);
      assert.equal(audit.status, status);
      assert.equal(audit.elapsed, '3分6秒');
      assert.equal(audit.message, '自动重试，保留历史审核信息');
    });
  }
}

function progressFixture() {
  const nodes = new Map();
  const streams = [];
  function element(selector) {
    if (!nodes.has(selector)) {
      const node = {style: {}, textContent: '', children: [], listeners: new Map(),
        appendChild(child) { this.children.push(child); }, scrollIntoView() {},
        addEventListener(type, listener) { this.listeners.set(type, listener); }};
      Object.defineProperty(node, 'innerHTML', {
        get() { return this.html || ''; },
        set(value) { this.html = value; this.children = []; },
      });
      nodes.set(selector, node);
    }
    return nodes.get(selector);
  }
  class EventSource {
    constructor(url) { this.url = url; streams.push(this); }
    close() {}
  }
  const renderer = vm.createContext({Date: FixedDate, Promise,
    $: element,
    document: {querySelector: element, createElement: () => ({innerHTML: '', className: ''})},
    EventSource,
    renderJobSummary() {}, updateLaunchSummary() {}, switchWorkspaceView() {},
    clearJobProgress() {}, observeJobCompletion() {}, updateTaskCounts() {}, renderFilteredJobList() {},
    updateTaskRecord() {}, jobCancelAction() { return ''; }, statusClass: value => value,
    renderResult() {}, loadCreditsPanel: () => Promise.resolve(), refreshJobList() {},
  });
  const marker = '$("#job-list")?.addEventListener("click",';
  const start = source.indexOf(marker);
  assert.ok(start >= 0, 'task history binds its real click listener');
  const end = source.indexOf('\n});', start);
  assert.ok(end > start);
  const bindings = source.slice(start, end + '\n});'.length);
  vm.runInContext(`let evtSource = null, activeJobStatus = null, displayedJobStatus = null, viewedJobId = null, focusJobResult = false, allJobs = [];\n`
    + [...names, 'renderStages', 'watchJob', 'updateWatchedJob', 'isActiveJob', 'jobTitle', 'escapeHtml'].map(shippedFunction).join('\n')
    + '\n' + bindings + '\nglobalThis.watch = watchJob;', renderer);
  return {
    open(entry, id) {
      if (entry === 'current') renderer.watch(id);
      else element('#job-list').listeners.get('click')({
        target: {closest: selector => selector === '[data-job-id]' ? {dataset: {jobId: id}} : null},
      });
    },
    receive(job) { streams.at(-1).onmessage({data: JSON.stringify(job)}); },
    rows() { return element('#stage-list').children; },
  };
}

for (const entry of ['current', 'history']) {
  for (const mode of Object.keys(modeTitles)) {
    for (const status of ['queued', 'running', 'done']) {
      test(`${entry} ${mode} ${status} progress card renders unchecked audit last as 跳过`, () => {
        const fixture = progressFixture();
        const job = completedJob(mode, {enable_safety_audit: false});
        job.id = `${entry}-${mode}-${status}`;
        job.status = status;
        job.stages.safety_audit = {status: 'pending'};
        fixture.open(entry, job.id);
        fixture.receive(job);
        const rows = fixture.rows();
        assert.equal(rows.length, modeTitles[mode].length);
        assert.match(rows.at(-1).innerHTML, /<strong>内容安全审核<\/strong>/);
        assert.match(rows.at(-1).innerHTML, /class="badge skipped">跳过<\/span>/);
        assert.match(rows.at(-1).innerHTML, /未开启敏感内容检测/);
        assert.equal(rows.at(-1).className, 'stage-item stage-skipped');
      });
    }
  }
}

test('workspace and design-preview progress cards load the same application renderer', () => {
  for (const filename of ['index.html', 'design-preview.html']) {
    const html = fs.readFileSync(path.join(__dirname, '../static', filename), 'utf8');
    assert.match(html, /id="stage-list"/);
    assert.match(html, /<script[^>]+src=["'][^"']*app\.js(?:\?[^"']*)?["']/);
  }
});

test('queue action writes one cancel request and uses the returned refund state', async () => {
  const requests = [], records = [], alerts = [];
  let resolveRequest;
  const response = new Promise(resolve => { resolveRequest = resolve; });
  const renderer = vm.createContext({
    window: {confirm: () => true},
    alert: message => alerts.push(message),
    apiFetch(url, options) { requests.push([url, options.method]); return response; },
    isCurrentJobSubmission: (version, userId) => version === 1 && userId === 7,
    updateCreditUI() {}, updateBillingPreview() {}, loadCreditsPanel() {},
    observeJobCompletion() {}, renderFilteredJobList() {}, refreshJobList() {},
    updateTaskRecord: job => records.push(job),
  });
  vm.runInContext(`let currentUser = {id:7}, authStateVersion = 1, currentCredits = null;
    let viewedJobId = null, evtSource = null, displayedJobStatus = null;
    const cancellingJobs = new Set();
    ${['jobCancelAction', 'cancelQueuedJob', 'escapeHtml'].map(shippedFunction).join('\n')}
    globalThis.actions = {jobCancelAction, cancelQueuedJob, credits: () => currentCredits};`, renderer);
  assert.match(renderer.actions.jobCancelAction({id: 'sample', status: 'queued'}), /取消排队/);
  assert.equal(renderer.actions.jobCancelAction({id: 'sample', status: 'running'}), '');
  const button = {dataset: {cancelJob: 'sample'}, textContent: '取消排队', disabled: false};
  const first = renderer.actions.cancelQueuedJob(button);
  await renderer.actions.cancelQueuedJob(button);
  assert.equal(button.disabled, true);
  assert.deepEqual(requests, [['/api/jobs/sample/cancel', 'POST']]);
  const job = {id: 'sample', status: 'cancelled', billing: {status: 'refunded'}};
  resolveRequest({ok: true, json: async () => ({job, credits: {balance: 30, frozen: 0}})});
  await first;
  assert.deepEqual(records, [job]);
  assert.equal(renderer.actions.credits().frozen, 0);
  assert.equal(renderer.actions.jobCancelAction(job), '');
  assert.equal(alerts.length, 0);
});

test('backend safety execution remains before analysis and rendering', () => {
  const backend = fs.readFileSync(path.join(__dirname, '../app/jobstore.py'), 'utf8');
  const order = backend.match(/STAGE_ORDER\s*=\s*\[([\s\S]*?)\]/);
  assert.ok(order);
  const stages = [...order[1].matchAll(/"(\w+)"/g)].map(match => match[1]);
  assert.ok(stages.indexOf('safety_audit') < stages.indexOf('plot_analysis'));
  assert.ok(stages.indexOf('safety_audit') < stages.indexOf('render'));
});
