// Run with: node tests/narration_speed_ui_regression.cjs
// Actual shipped restore/submit functions, isolated from browser and network.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const {test} = require('node:test');
const source = fs.readFileSync(path.join(__dirname, '../static/app.js'), 'utf8');
const html = fs.readFileSync(path.join(__dirname, '../static/index.html'), 'utf8');

function shipped(name) {
  const start = source.search(new RegExp(`^(?:async )?function ${name}\\(`, 'm'));
  assert.ok(start >= 0, name);
  const tail = source.slice(start), end = tail.search(/^\}/m);
  assert.ok(end >= 0, name);
  return tail.slice(0, end + 1);
}
function binding(marker) {
  const start = source.indexOf(marker);
  assert.ok(start >= 0, marker);
  return source.slice(start, source.indexOf('\n});', start) + 4);
}
function attrs(markup) {
  return Object.fromEntries([...markup.matchAll(/([\w-]+)(?:="([^"]*)")?/g)]
    .map(([, key, value]) => [key, value ?? '']));
}

function fixture() {
  const elements = new Map(), controls = [], calls = [], counters = {watch:0, reset:0};
  const node = selector => {
    if (!elements.has(selector)) elements.set(selector, {
      style:{}, dataset:{}, hidden:false, textContent:'', innerHTML:'', listeners:new Map(),
      classList:{toggle() {}}, addEventListener(type, fn) { this.listeners.set(type, fn); },
      querySelectorAll: () => [], replaceChildren() {}, pause() {}, load() {}, removeAttribute() {},
    });
    return elements.get(selector);
  };
  const form = node('#job-form');
  const createControl = (data, options = []) => {
    const field = {type:data.type || 'select-one', name:data.name, value:data.value ?? options[0]?.value ?? '',
      checked:Object.hasOwn(data,'checked'), required:Object.hasOwn(data,'required'), files:[], options,
      dataset:{}, listeners:new Map(), add(option) { this.options.push(option); },
      addEventListener(type, fn) { this.listeners.set(type, fn); },
      dispatchEvent(event) { this.listeners.get(event.type)?.(event); }};
    if (field.type === 'radio') {
      let checked = field.checked;
      Object.defineProperty(field,'checked', {get:()=>checked, set:value=>{
        checked=!!value;
        if (checked) controls.filter(control=>control!==field && control.name===field.name).forEach(control=>{control.checked=false;});
      }});
    }
    const initial = {value:field.value, checked:field.checked};
    field.reset = () => { field.value=initial.value; field.checked=initial.checked; field.files=[]; };
    controls.push(field);
    if (!['radio'].includes(field.type)) form[field.name] = field;
    if (data.id) elements.set('#'+data.id,field);
    return field;
  };
  const formMarkup = html.slice(html.indexOf('<form id="job-form"'), html.indexOf('</form>',html.indexOf('<form id="job-form"')));
  for (const match of formMarkup.matchAll(/<input\b([^>]+)>/g)) {
    const data=attrs(match[1]); if(data.name) createControl(data);
  }
  for (const match of formMarkup.matchAll(/<select\b([^>]+)>([\s\S]*?)<\/select>/g)) {
    const data=attrs(match[1]);
    const options=[...match[2].matchAll(/<option\b([^>]*)>([^<]*)<\/option>/g)].map(item=>({
      ...attrs(item[1]), text:item[2], selected:/\bselected\b/.test(item[1]),
    }));
    data.value=options.find(option=>option.selected)?.value ?? options[0]?.value ?? '';
    if(data.name) createControl(data,options);
  }
  form.elements={namedItem:name=>form[name] || null};
  form.querySelectorAll=selector=>{
    const name=selector.match(/\[name="([^"]+)"\]/)?.[1];
    return name ? controls.filter(control=>control.name===name) : [];
  };
  form.reset=()=>{ counters.reset++; controls.forEach(control=>control.reset()); };
  const mode=()=>controls.filter(control=>control.name==='mode').find(control=>control.checked)?.value || 'plot';
  const selectMode=value=>controls.filter(control=>control.name==='mode').forEach(control=>{ control.checked=control.value===value; });
  const context=vm.createContext({console,Map,Set,Promise,AbortController,setTimeout,clearTimeout,
    document:{querySelector:node,getElementById:()=>null,querySelectorAll:()=>[]},
    Event:class { constructor(type){this.type=type;} }, Option:class { constructor(text,value){this.text=text;this.value=value;} },
    FormData:class { constructor(){this.values=[];} append(name,value){this.values.push([name,value]);} },
    URL:{revokeObjectURL(){}},
    currentMode:mode, selectedBgmSource:()=>controls.filter(control=>control.name==='bgm_source_choice').find(control=>control.checked)?.value || 'none',
    MODE_COPY:Object.fromEntries(['plot','narration','beat','concat'].map(mode=>[mode,{title:mode,copy:mode,tags:[]} ])),
    maskVideo:node('#mask-video'),dedupeVideo:node('#dedupe-video'),dedupePreview:node('#dedupe-overlay-preview'),
    videoURL:null,dedupeVideoURL:null,dedupeOverlayURL:null,
    updateSourceAudio(){}, updateSafetyAuditControl(){}, updateConcatTrimControls(){},
    updateBillingPreview(){context.updateLaunchSummary();}, updateSubtitlePreview(){}, applyBgmRecommendation(){}, syncFeatureToggleRows(){},
    updateVoiceOptions(){}, syncStateFromInputs(){}, syncDedupeStateFromInputs(){},
    renderDraftAttachments(){}, renderVideoOrder(){}, updateDedupeStageLayout(){},updateBgmSourcePanels(){},
    loadMaskPreview(){},loadDedupePreview(){},
    concatTrimSettings:()=>({enabled:false,seconds:2}), concatTrimIssue:()=>'',
    currentBgmTrack:()=>null, renderBillingPreview(){},
    estimateBilling:()=>({known:true,amount:10,version:'2026-12-02'}),
    billingErrorMessage:(_,fallback)=>fallback,
    escapeHtml:String, modeLabel:String, formatDuration:String,
    updateCreditUI(){},refreshJobList(){},
    loadCreditsPanel(){},
    observeJobCompletion(){},
    watchJob(){counters.watch++;},
    openAuthModal(){throw new Error('Unexpected auth');},openCreditsPage(){throw new Error('Unexpected purchase');},
    alert:message=>{throw new Error(message);},
    apiFetch:async (url,options)=>{
      calls.push({url,options});
      return {ok:true,status:200,json:async()=>({id:'new-task',credits:{balance:90,frozen:10}})};
    },
    fetch(){throw new Error('Network disabled');},
  });
  const prefix=source.slice(0,source.indexOf('const AUTH_COPY'));
  const names=['narrationSpeedLabel','updateNarrationSpeedControl','applyMode','updateLaunchSummary',
    'clearRestoredDraft','applyRestoredDraft','draftAttachment','videoFileKey','isCurrentJobSubmission',
    'renderJobSummary','restoreFailedDraft'];
  vm.runInContext(prefix+'\n'+names.map(shipped).join('\n')+'\n'
    +binding('$("#job-form").narration_speed?.addEventListener("input"')+'\n'
    +binding('$("#job-form").addEventListener("submit"')+`
      globalThis.hooks={applyRestoredDraft,applyMode,restoreFailedDraft,renderJobSummary,narrationSpeedLabel,
        init(){currentUser={id:26};currentCredits={balance:100};},
        active(value){displayedJobStatus=value;},
        pending(value){jobSubmissionPending=value;},
        state(){return {active:displayedJobStatus,pending:jobSubmissionPending,restored:restoredDraft};}};
    `,context);
  context.hooks.init();
  return {hooks:context.hooks,node,form,calls,counters,selectMode,
    submit:()=>form.listeners.get('submit')({preventDefault(){},target:form})};
}
function draft(options={}) {
  return {id:'20261209-123456-abcdef',options:{mode:'narration',bgm_source:'none',source_audio:'none',
    target_duration:60,mask_enabled:false,dedupe_enabled:false,...options},
    attachments:{},videos:[{index:0,name:'episode.mp4',available:true,duration:90,width:1080,height:1920,size:1000}]};
}

test('HTML pace setting is labeled, narration-only and defaults to 1.0 with 0.05 increments',()=>{
  const input=html.match(/<input[^>]+name="narration_speed"[^>]*>/)?.[0];
  assert.ok(input);const data=attrs(input);
  assert.equal(data.type,'range');assert.equal(data.value,'1.0');assert.equal(data.min,'0.5');
  assert.equal(data.max,'2.0');assert.equal(data.step,'0.05');
  assert.equal(data['aria-describedby'],'narration-speed-hint');
  assert.ok(html.indexOf(input)>html.indexOf('id="narration-options"'));
  assert.ok(html.indexOf(input)<html.indexOf('id="subtitle-preview-panel"'));
});
for(const value of [0.5,0.55,0.85,0.9,0.95,1,1.05,1.1,1.15,1.2,1.25,1.95,2]){
  test(`restored ${value} pace keeps exact form value and precise label without generating`,()=>{
    const f=fixture();f.hooks.applyRestoredDraft(draft({narration_speed:value}));
    assert.equal(Number(f.form.narration_speed.value),value);
    assert.equal(f.node('#narration-speed-value').textContent,f.hooks.narrationSpeedLabel(value));
    assert.equal(f.calls.length,0);assert.equal(f.counters.watch,0);
    assert.ok(f.node('#launch-enhancements').textContent.includes(f.hooks.narrationSpeedLabel(value)));
  });
}
test('restoring an older draft after a faster draft returns pace and label to 1.0',()=>{
  const f=fixture();f.hooks.applyRestoredDraft(draft({narration_speed:1.25}));
  f.hooks.applyRestoredDraft(draft());
  assert.equal(f.form.narration_speed.value,'1.0');assert.equal(f.node('#narration-speed-value').textContent,'1.0×');
});
test('editing restored speed submits it only when the user explicitly starts generation',async()=>{
  const f=fixture();f.hooks.applyRestoredDraft(draft({narration_speed:0.9}));
  f.form.narration_speed.value='1.05';f.form.narration_speed.dispatchEvent({type:'input'});
  assert.equal(f.node('#narration-speed-value').textContent,'1.05×');assert.equal(f.calls.length,0);
  await f.submit();assert.equal(f.calls.length,1);assert.equal(f.calls[0].url,'/api/jobs');
  const fields=new Map(f.calls[0].options.body.values);
  assert.equal(fields.get('narration_speed'),'1.05');assert.equal(fields.get('draft_source_job_id'),'20261209-123456-abcdef');
  assert.equal(fields.get('mode'),'narration');assert.equal(f.counters.watch,1);
});
for(const mode of ['plot','beat','concat']){
  test(`${mode} still submits, hides speech pace controls and omits pace from summaries`,async()=>{
    const f=fixture();f.hooks.applyRestoredDraft(draft({mode,narration_speed:1.2}));
    assert.equal(f.node('#narration-options').style.display,'none');
    assert.ok(!f.node('#launch-enhancements').textContent.includes('语速'));
    f.hooks.renderJobSummary({options:{mode,narration_speed:1.2},billing:{},media:[]});
    assert.ok(!f.node('#job-summary').innerHTML.includes('解说语速'));
    await f.submit();assert.equal(new Map(f.calls[0].options.body.values).get('mode'),mode);
  });
}
test('old narration job summary defaults to 1.0 and a new summary preserves 1.15',()=>{
  const f=fixture();
  for(const [options,label] of [[{mode:'narration'},'1.0×'],[{mode:'narration',narration_speed:1.15},'1.15×']]){
    f.hooks.renderJobSummary({options,billing:{},media:[]});assert.ok(f.node('#job-summary').innerHTML.includes(label));
  }
});
test('an upload in flight blocks duplicate posts and draft restoration',async()=>{
  const f=fixture();f.hooks.applyRestoredDraft(draft({narration_speed:1.15}));f.hooks.active('running');
  f.hooks.pending(true);
  await f.hooks.restoreFailedDraft('another-job',f.node('#restore-button'));await f.submit();
  assert.equal(f.hooks.state().active,'running');assert.equal(f.form.narration_speed.value,'1.15');
  assert.equal(f.calls.length,0);assert.equal(f.counters.watch,0);
});
test('a queued or running result does not block submitting a second job',async()=>{
  const f=fixture();f.hooks.applyRestoredDraft(draft({narration_speed:1.15}));
  f.hooks.active('queued');await f.submit();
  f.hooks.active('running');f.form.narration_speed.value='0.9';await f.submit();
  assert.equal(f.calls.length,2);assert.equal(f.counters.watch,2);
  assert.deepEqual(f.calls.map(call=>new Map(call.options.body.values).get('narration_speed')), ['1.15','0.9']);
});
test('waiting for a render worker remains pending with the existing resource-wait message',()=>{
  const context=vm.createContext({});
  vm.runInContext(shipped('aggregateUserStage')+'\nglobalThis.aggregate=aggregateUserStage;',context);
  const row=context.aggregate({stages:{render:{status:'pending',message:'等待视频合成资源'}}},
    {title:'视频合成',stages:['render'],idle:'正在合成视频'});
  assert.equal(row.status,'pending');assert.equal(row.message,'等待视频合成资源');assert.equal(row.progress,0);
});
