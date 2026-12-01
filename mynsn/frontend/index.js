
const $ = (id) => document.getElementById(id);
const APP_BASE_URL = new URL('.', document.currentScript?.src || document.baseURI);

function appUrl(path) {
  return new URL(String(path).replace(/^\/+/, ''), APP_BASE_URL).toString();
}

function appWebSocketUrl(path) {
  const url = new URL(String(path).replace(/^\/+/, ''), APP_BASE_URL);
  url.protocol = url.protocol === 'https:' ? 'wss:' : 'ws:';
  return url.toString();
}

let analyzeResult = null;
let selectedFuncIdx = 0;
let currentJobId = null;
let ws = null;
let currentStep = 1;
let currentEnvId = null;
let currentRunId = null;
let parsedRequirements = [];
let requirementAmbiguities = [];
const REQUIREMENT_DRAFTS_KEY = 'mynsn.requirementDrafts.v1';

function initialVizState() {
  return { runStatus:'idle', activeLayer:null, stage:'', iteration:0, activeObligationId:null,
    obligations:{}, rawCoverage:0, feasibleCoverage:0, lastSequence:0,
    instrumented:0, instrumentationTotal:0, instrumentedCondition:null,
    executedLines:[], activeTestId:null, instrumentedProbes:[],
    llmAttempt:null, retryReason:null, maskPatch:null,
    loopB: { mutants:{}, order:[], activeMutantId:null, started:false, activeStage:null, candidatesFeed:[], touchedConditionIds:[] } };
}

const vizReplay = { events:[], cursor:-1, state:initialVizState(), playing:false, speed:1,
  timer:null, liveTimer:null, pendingDoneJobId:null,
  mode:'idle', followLive:true, latestRaw:null, autoAdvance:false };

function cloneVizState(state) {
  return { ...state, obligations:{...state.obligations},
    instrumentedProbes:[...state.instrumentedProbes],
    loopB: { ...state.loopB, mutants:{...state.loopB.mutants}, order:[...state.loopB.order],
      candidatesFeed:[...state.loopB.candidatesFeed],
      touchedConditionIds:[...state.loopB.touchedConditionIds] } };
}

function reduceVizEvent(state, event) {
  const next = cloneVizState(state);
  next.lastSequence = event.sequence || next.lastSequence;
  if (event.iteration != null) next.iteration = event.iteration;
  if (event.layer != null) next.activeLayer = event.layer;
  if (event.stage) next.stage = event.stage;
  const p = event.payload || {};
  if (event.type === 'run_started') next.runStatus = 'running';
  if (event.type === 'instrumentation_started') {
    next.instrumented = 0;
    next.instrumentationTotal = p.total || 0;
    next.instrumentedCondition = null;
  }
  if (event.type === 'condition_instrumented') {
    next.instrumented = p.index || next.instrumented + 1;
    next.instrumentationTotal = p.total || next.instrumentationTotal;
    next.instrumentedCondition = p;
    if (!next.instrumentedProbes.some((probe) => probe.condition_id === p.condition_id)) {
      next.instrumentedProbes.push(p);
    }
  }
  if (event.type === 'obligations_created') {
    p.obligations.forEach((o) => { next.obligations[o.id] = {...o, status:o.status || 'pending'}; });
  }
  if (event.type === 'gap_selected') {
    if (next.activeObligationId && next.obligations[next.activeObligationId]?.status === 'active') {
      next.obligations[next.activeObligationId] = {...next.obligations[next.activeObligationId], status:'pending'};
    }
    next.activeObligationId = p.obligation_id;
    if (next.obligations[p.obligation_id]) next.obligations[p.obligation_id] = {...next.obligations[p.obligation_id], status:'active'};
    next.llmAttempt = null; next.retryReason = null; next.maskPatch = null;
  }
  if (event.type === 'candidate_generated') { next.llmAttempt = null; }
  if (event.type === 'test_executed') {
    next.executedLines = Array.isArray(p.executed_lines) ? p.executed_lines : [];
    next.activeTestId = p.test_id || null;
  }
  if (event.type === 'obligation_resolved' && next.obligations[p.obligation_id]) {
    next.obligations[p.obligation_id] = {...next.obligations[p.obligation_id], status:p.status, test_case:p.test_case || null};
  }
  if (event.type === 'smt_retry') { next.retryReason = p.reason || null; next.maskPatch = null; }
  if (event.type === 'mask_patch_progress') { next.maskPatch = {...p}; next.retryReason = null; }
  if (event.type === 'llm_attempt') { next.llmAttempt = {...p}; }
  if (event.type === 'coverage_updated') {
    next.rawCoverage = Number(p.raw || 0);
    next.feasibleCoverage = Number(p.feasible || 0);
  }
  if (event.type === 'run_completed') { next.runStatus='completed'; next.activeLayer=null; next.stage='completed'; }
  if (event.type === 'run_failed') { next.runStatus='failed'; next.activeLayer=null; next.stage='failed'; }
  if (LOOP_B_EVENT_TYPES.has(event.type)) next.loopB = applyLoopBEvent(next.loopB, event.type, p);
  return next;
}

const LOOP_B_EVENT_TYPES = new Set([
  'mutant_selected', 'mutant_skipped', 'mutant_resolved',
  'mutation_llm_attempt', 'mutation_candidate_evaluated',
]);

function applyLoopBEvent(loopB, type, p) {
  const mutantId = p.mutant_id;
  if (!mutantId) return loopB;
  const next = { ...loopB, mutants:{...loopB.mutants}, order:[...loopB.order],
    candidatesFeed:[...loopB.candidatesFeed],
    touchedConditionIds:[...loopB.touchedConditionIds], started:true };
  if (!next.mutants[mutantId]) {
    next.mutants[mutantId] = { mutant_id:mutantId, status:'pending', attempts:0, candidates:0 };
    next.order.push(mutantId);
  }
  let m = { ...next.mutants[mutantId] };
  if (type === 'mutant_selected') {
    m = { ...m, status:'running', operator:p.operator, decision_id:p.decision_id,
      condition_id:p.condition_id, index:p.index, total:p.total };
    next.activeMutantId = mutantId;
    next.activeStage = 1;
    if (p.condition_id && !next.touchedConditionIds.includes(p.condition_id)) {
      next.touchedConditionIds.push(p.condition_id);
    }
  } else if (type === 'mutant_skipped') {
    m = { ...m, status:'skipped', reason:p.reason };
  } else if (type === 'mutation_llm_attempt') {
    m = { ...m, attempts:p.attempt || m.attempts, maxAttempts:p.max_attempts, lastAttemptStatus:p.status };
    next.activeMutantId = mutantId;
    next.activeStage = 2;
  } else if (type === 'mutation_candidate_evaluated') {
    m = { ...m, candidates:m.candidates + 1, lastGapClassification:p.gap_classification,
      status: p.accepted_to_suite ? 'killed' : m.status };
    next.activeMutantId = mutantId;
    next.activeStage = 3;
    next.candidatesFeed.push({ mutant_id:mutantId, attempt:p.attempt,
      candidate_id:p.candidate_id, gap_classification:p.gap_classification,
      accepted_to_suite:p.accepted_to_suite, rejection_reason:p.rejection_reason,
      canonicalInput:p.canonical_input });
    if (next.candidatesFeed.length > 30) next.candidatesFeed.shift();
  } else if (type === 'mutant_resolved') {
    m = { ...m, status: p.status === 'KILLED' ? 'killed' : p.status === 'NOT_APPLICABLE' ? 'skipped' : 'not_killed',
      reason:p.stopping_reason, llmCalls:p.llm_calls, candidatesEvaluated:p.candidates_evaluated };
  }
  next.mutants[mutantId] = m;
  return next;
}

function vizEvent(type, layer, stage, iteration, payload={}) {
  return { schema_version:1, sequence:vizReplay.events.length + 1, type, layer, stage, iteration, payload };
}

let _lastHighlightSignature = '';

function renderVizState(state) {
  [1,2,3].forEach((layer) => {
    const node = $(`viz-layer-${layer}`);
    node.classList.toggle('active', state.activeLayer === layer);
    node.classList.toggle('done', state.runStatus === 'completed' || (state.activeLayer != null && layer < state.activeLayer));
  });
  const captions = {structure:'解析 Decision 與 Conditions', instrumentation:'插入條件觀測點', instrumentation_done:'插樁完成', gap_analysis:'選擇 MC/DC 缺口',
    mask_patch:'修補遮蔽欄位以確保可達性', test_generation:'生成候選測試', execution:'執行測試案例並記錄探針', validation:'執行並驗證 Independence Pair', completed:'生成完成', failed:'生成失敗'};
  $('viz-pipeline-caption').textContent = captions[state.stage] || (state.runStatus === 'running' ? '引擎執行中' : '尚未開始');
  const active = state.obligations[state.activeObligationId];
  const instrumenting = state.stage === 'instrumentation' && state.instrumentedCondition;
  $('viz-current-main').textContent = instrumenting ? `插樁 ${state.instrumentedCondition.condition_id} · ${state.instrumentedCondition.expression}` : active ? `${active.condition_id || ''} · ${active.expression || active.id} · ${active.direction || ''}` :
    (state.runStatus === 'completed' ? '測試生成完成' : state.runStatus === 'running' ? '分析與生成測試中' : '等待開始生成測試');

  let subStatus = '';
  if (state.llmAttempt) {
    const a = state.llmAttempt;
    const label = {calling:'呼叫中', network_error:'網路/連線錯誤，重試中', parse_error:'回應格式錯誤，重試中',
      validation_failed:'不符合約束，重試中', success:'已取得合法案例'}[a.status] || a.status;
    subStatus = `LLM${a.variable ? `（${a.variable}）` : ''} 第 ${a.attempt}/${a.max_attempts} 次嘗試・${label}`;
  } else if (state.maskPatch) {
    const m = state.maskPatch;
    subStatus = `修補欄位 ${m.variable}（${m.index}/${m.total}）`;
  } else if (state.retryReason) {
    const label = {PATH_UNSAT:'路徑暫時不可行，調整模式重試', SMT_UNSAT_SKIPPED:'目前解已窮盡，暫時跳過',
      SMT_TIMEOUT_SKIPPED:'Z3 求解逾時，暫時跳過', GATE_TEMP_SKIP:'嘗試次數已達上限，稍後再回來重試',
      GATE_EXHAUSTED:'已放棄此缺口（GATE_EXHAUSTED）'}[state.retryReason] || state.retryReason;
    subStatus = label;
  }
  $('viz-current-sub').textContent = state.stage === 'instrumentation' ? `觀測點 ${state.instrumented} / ${state.instrumentationTotal || '?'}` :
    subStatus ? `Iteration ${state.iteration} ・ ${subStatus}` : `Iteration ${state.iteration}`;
  $('viz-raw-coverage').textContent = `${Math.round(state.rawCoverage * 1000) / 10}%`;
  $('viz-feasible-coverage').textContent = `${Math.round(state.feasibleCoverage * 1000) / 10}%`;
  renderVizMatrix(state);
  renderExecutedLines(state.executedLines);
  const infeasibleIds = Object.values(state.obligations)
    .filter((o) => o.status === 'infeasible')
    .map((o) => o.condition_id);
  const highlightSignature = `${state.instrumentedProbes.length}|${[...new Set(infeasibleIds)].sort().join(',')}`;
  if (highlightSignature !== _lastHighlightSignature) {
    _lastHighlightSignature = highlightSignature;
    refreshLockedCodeEditor();
  }
  updateActiveProbeHighlight(state.loopB.touchedConditionIds);
  updateLiveFocusHighlight(computeLiveFocusConditionId(state));
  renderLoopBPanel(state.loopB);

  if (state.loopB.started && currentStep === 4) {
    goToStep(4.5);
  }
  renderReplayControls();
}

function renderVizMatrix(state) {
  const matrix = $('viz-matrix');
  const groups = {};
  Object.values(state.obligations).forEach((o) => {
    const cid = o.condition_id || o.id;
    if (!groups[cid]) groups[cid] = {expression:o.expression || cid};
    groups[cid][o.direction] = o;
  });
  const rows = Object.entries(groups);
  if (!rows.length) { matrix.innerHTML='<div class="viz-empty" style="grid-column:1/-1">分析完成後顯示 obligations</div>'; return; }
  const cell = (o) => o ? `<div class="viz-obligation ${escapeHtml(o.status || 'pending')}" title="${escapeHtml(o.status || 'pending')}">${o.status === 'covered' ? '✓' : o.status === 'infeasible' ? '—' : o.status === 'gate_exhausted' ? '✕' : o.status === 'active' ? '●' : o.status === 'pending' ? '○' : '!'}</div>` : '<div class="viz-obligation pending">○</div>';
  matrix.innerHTML = '<div class="viz-matrix-head">Condition</div><div class="viz-matrix-head">T→F</div><div class="viz-matrix-head">F→T</div>' +
    rows.map(([cid,g]) => `<div class="viz-condition" title="${escapeHtml(g.expression)}">${escapeHtml(cid)} · ${escapeHtml(g.expression)}</div>${cell(g.T2F)}${cell(g.F2T)}`).join('');
}

function renderReplayControls() {
  const total = vizReplay.events.length;
  $('replay-timeline').max = Math.max(0, total - 1);
  $('replay-timeline').value = Math.max(0, vizReplay.cursor);
  $('replay-position').textContent = `事件 ${Math.max(0, vizReplay.cursor + 1)} / ${total}`;
  $('replay-play').textContent = vizReplay.playing ? 'Ⅱ' : '▶';
  $('viz-mode-label').textContent = vizReplay.mode === 'live' ? '即時執行' : vizReplay.mode === 'evidence' ? '覆蓋形成過程' : vizReplay.mode === 'replay' ? '歷史重播' : '等待執行';
  $('viz-live-dot').classList.toggle('live', vizReplay.mode === 'live');
  $('replay-live').classList.toggle('hidden', vizReplay.mode !== 'live' || vizReplay.followLive);
  $('replay-stop').classList.toggle('hidden', vizReplay.mode !== 'live');
}

function pauseVizReplay() { vizReplay.playing=false; clearTimeout(vizReplay.timer); vizReplay.timer=null; renderReplayControls(); }
function seekVizReplay(index) {
  pauseVizReplay();
  const target = Math.max(-1, Math.min(index, vizReplay.events.length - 1));
  let state = initialVizState();
  for (let i=0; i<=target; i++) state = reduceVizEvent(state, vizReplay.events[i]);
  vizReplay.cursor=target; vizReplay.state=state; vizReplay.followLive = target === vizReplay.events.length - 1;
  renderVizState(state);
}
function stepVizReplay() { if (vizReplay.cursor >= vizReplay.events.length - 1) { pauseVizReplay(); return false; } seekVizReplay(vizReplay.cursor + 1); return true; }
function playVizReplay() {
  if (vizReplay.playing) { pauseVizReplay(); return; }
  if (vizReplay.cursor >= vizReplay.events.length - 1) seekVizReplay(-1);
  vizReplay.playing=true; renderReplayControls();
  const tick=()=>{
    if (!vizReplay.playing) return;
    if (!stepVizReplay()) {
      if (vizReplay.autoAdvance) {
        vizReplay.autoAdvance=false;
        if (vizReplay.state.loopB && vizReplay.state.loopB.started) {
          vizReplay.timer=setTimeout(() => {
            goToStep(4.5);
            vizReplay.timer=setTimeout(() => { goToStep(5); switchCodeTab('report'); }, 1200);
          }, 500);
        } else {
          vizReplay.timer=setTimeout(()=>{ goToStep(5); switchCodeTab('report'); }, 500);
        }
      }
      return;
    }
    vizReplay.playing=true;
    vizReplay.timer=setTimeout(tick, 650 / vizReplay.speed);
    renderReplayControls();
  };
  tick();
}
function loadVizEvents(events, mode='replay', autoplay=false) {
  pauseVizReplay();
  clearTimeout(vizReplay.liveTimer); vizReplay.liveTimer=null; vizReplay.pendingDoneJobId=null;
  vizReplay.events=events.map((e,i)=>({...e, sequence:i+1})); vizReplay.cursor=-1;
  vizReplay.state=initialVizState(); vizReplay.mode=mode; vizReplay.followLive=true;
  vizReplay.autoAdvance = mode === 'evidence';
  renderVizState(vizReplay.state);
  if (autoplay) playVizReplay(); else if (mode === 'live') seekVizReplay(vizReplay.events.length - 1);
}
function appendLiveVizEvent(event) {
  event.sequence=vizReplay.events.length+1; vizReplay.events.push(event);
  if (!vizReplay.followLive) { renderReplayControls(); return; }
  scheduleLiveVizDrain();
}

function liveVizDelay(event) {
  const delays = {
    run_started:220, instrumentation_started:300, condition_instrumented:320,
    instrumentation_completed:380, obligations_created:420, gap_selected:300,
    candidate_generated:360, test_executed:430, obligation_resolved:320,
    coverage_updated:420, run_completed:350,
  };
  const backlog = vizReplay.events.length - vizReplay.cursor - 1;
  const base = delays[event?.type] || 220;
  return Math.max(backlog > 24 ? 70 : 120, base / vizReplay.speed);
}

function scheduleLiveVizDrain() {
  if (vizReplay.liveTimer || vizReplay.mode !== 'live' || !vizReplay.followLive) return;
  const drain = () => {
    vizReplay.liveTimer = null;
    if (vizReplay.cursor < vizReplay.events.length - 1) {
      const event = vizReplay.events[vizReplay.cursor + 1];
      vizReplay.state = reduceVizEvent(vizReplay.state, event);
      vizReplay.cursor += 1;
      renderVizState(vizReplay.state);
      vizReplay.liveTimer = setTimeout(drain, liveVizDelay(event));
      return;
    }
    if (vizReplay.pendingDoneJobId) {
      const jobId = vizReplay.pendingDoneJobId;
      vizReplay.pendingDoneJobId = null;
      loadResult(jobId);
    }
  };
  vizReplay.liveTimer = setTimeout(drain, 0);
}

function finishLiveVisualization(jobId) {
  vizReplay.pendingDoneJobId = jobId;
  scheduleLiveVizDrain();
}

function synthesizeVizEvents(raw) {
  const events=[]; const add=(type,layer,stage,iteration,payload={})=>events.push({type,layer,stage,iteration,payload});
  add('run_started',1,'structure',0);
  const gaps=Object.entries(raw.gap_coverage_map || {}).map(([id,g])=>({id,...g}));
  const conditions=[];
  const seenConditions=new Set();
  gaps.forEach((g)=>{ const cid=g.condition_id || g.id; if (!seenConditions.has(cid)) { seenConditions.add(cid); conditions.push({condition_id:cid,expression:g.condition_expr || cid}); } });
  add('instrumentation_started',1,'instrumentation',0,{total:conditions.length});
  conditions.forEach((condition,index)=>add('condition_instrumented',1,'instrumentation',0,{...condition,index:index+1,total:conditions.length}));
  add('instrumentation_completed',1,'instrumentation_done',0,{total:conditions.length});
  add('obligations_created',1,'structure',0,{obligations:gaps.map((g)=>({id:g.id, condition_id:g.condition_id || g.id, expression:g.condition_expr || g.condition_id || g.id, direction:g.flip_direction, status:'pending'}))});
  const details=raw.iteration_details || [];
  const tests=raw.test_suite || [];
  let covered=0; let infeasible=0;
  const orderedGaps=[...gaps].sort((a,b)=>(a.status === 'covered' ? 0 : a.status === 'infeasible' ? 1 : 2) - (b.status === 'covered' ? 0 : b.status === 'infeasible' ? 1 : 2));
  orderedGaps.forEach((g,index)=>{
    add('gap_selected',2,'gap_analysis',(raw.iteration_count || details.length) + index,{obligation_id:g.id});
    const candidate=g.test_case || (g.status === 'covered' && tests.length ? tests[index % tests.length] : null);
    if (candidate) add('candidate_generated',3,'test_generation',(raw.iteration_count || details.length) + index,{test_id:candidate.__test_id || `Pair-${index+1}`,inputs:candidate,status:'驗證中'});
    add('obligation_resolved',2,'validation',(raw.iteration_count || details.length) + index,{obligation_id:g.id,status:g.status || 'uncovered',test_case:g.test_case});
    if (g.status === 'covered') covered += 1;
    if (g.status === 'infeasible') infeasible += 1;
    add('coverage_updated',2,'validation',(raw.iteration_count || details.length) + index,{raw:gaps.length ? covered / gaps.length : 0, feasible:(gaps.length - infeasible) ? covered / (gaps.length - infeasible) : 1});
  });
  add('coverage_updated',2,'validation',raw.iteration_count || details.length,{raw:raw.raw_coverage ?? raw.final_coverage ?? 0, feasible:raw.feasible_coverage ?? raw.final_coverage ?? 0});
  add('run_completed',null,'completed',raw.iteration_count || details.length);
  return events.map((e,i)=>({...e,sequence:i+1,schema_version:1}));
}

function visualizationEventsForResult(raw) {
  const stored=raw.visualization_events || [];
  if (!stored.length) return synthesizeVizEvents(raw);
  return stored.map((event,index)=>({
    schema_version:1,
    sequence:event.sequence || index+1,
    type:event.event_type || event.type,
    layer:event.layer,
    stage:event.stage,
    iteration:event.payload?.iteration ?? event.iteration ?? undefined,
    payload:event.payload || {},
  }));
}

const vizSidebar = $('test-viz-sidebar');
$('step-progress').prepend(vizSidebar);
$('btn-collapse-viz').remove();
const vizCancel = $('btn-cancel');
vizCancel.className = 'btn btn-ghost viz-cancel';
vizCancel.textContent = '×';
vizCancel.title = '取消並返回上一步';
vizSidebar.querySelector('.viz-header').appendChild(vizCancel);
$('replay-restart').onclick=()=>seekVizReplay(-1);
$('replay-previous').onclick=()=>seekVizReplay(vizReplay.cursor-1);
$('replay-next').onclick=()=>seekVizReplay(vizReplay.cursor+1);
$('replay-play').onclick=playVizReplay;
$('replay-speed').onchange=()=>{ vizReplay.speed=Number($('replay-speed').value); };
$('replay-timeline').oninput=()=>seekVizReplay(Number($('replay-timeline').value));
$('replay-live').onclick=()=>{ vizReplay.followLive=true; seekVizReplay(vizReplay.events.length-1); };

function requirementDraftKey() {
  if (!analyzeResult || !analyzeResult.functions[selectedFuncIdx]) return null;
  const source = lockedSourceCode || $('source-code').value;
  let hash = 2166136261;
  for (let i = 0; i < source.length; i++) {
    hash ^= source.charCodeAt(i);
    hash = Math.imul(hash, 16777619);
  }
  return `${analyzeResult.functions[selectedFuncIdx].name}:${(hash >>> 0).toString(16)}`;
}

function loadRequirementDrafts() {
  try { return JSON.parse(localStorage.getItem(REQUIREMENT_DRAFTS_KEY) || '{}'); }
  catch (err) { return {}; }
}

function saveRequirementDraft() {
  if (currentEnvId) return;
  const key = requirementDraftKey();
  if (!key) return;
  const drafts = loadRequirementDrafts();
  drafts[key] = {
    text: $('domain-context').value,
    requirements: parsedRequirements,
    ambiguities: requirementAmbiguities,
    item_format_version: 3,
  };
  try { localStorage.setItem(REQUIREMENT_DRAFTS_KEY, JSON.stringify(drafts)); }
  catch (err) {  }
}

function restoreRequirementDraft() {
  const draft = loadRequirementDrafts()[requirementDraftKey()] || { text: '' };
  $('domain-context').value = draft.text || '';
  parsedRequirements = draft.item_format_version === 3 ? (draft.requirements || []) : [];
  requirementAmbiguities = draft.item_format_version === 3 ? (draft.ambiguities || []) : [];
  renderParsedRequirements();
}

const REQ_CATEGORY_LABELS = { input: '輸入', behavior: '行為', boundary: '邊界' };

function buildRequirementRows(requirements) {
  return requirements.map((req) => {
    const categoryLabel = REQ_CATEGORY_LABELS[req.category] || req.category;
    const params = (req.parameters || []).map((p) => `<code>${escapeHtml(p)}</code>`).join('');
    return (
      `<tr><td><span class="req-category-badge ${escapeHtml(req.category || '')}">${escapeHtml(categoryLabel)}</span></td>` +
      `<td class="req-statement" title="${escapeHtml('原文：' + (req.source_quote || ''))}">` +
        `<span class="req-statement-id">${escapeHtml(req.id)}</span>${escapeHtml(req.statement)}</td>` +
      `<td class="req-params">${params || '—'}</td></tr>`
    );
  }).join('');
}

function renderParsedRequirements() {
  const hasContent = parsedRequirements.length > 0 || requirementAmbiguities.length > 0 ||
    Boolean($('domain-context').value.trim());
  updateNotebookCounts();

  // 步驟二的摘要可以直接點開筆記本的需求頁
  const stepHint = $('requirement-summary-hint');
  stepHint.classList.toggle('hidden', parsedRequirements.length === 0);
  stepHint.classList.add('notebook-link');
  stepHint.textContent = parsedRequirements.length
    ? `已解析 ${parsedRequirements.length} 條需求，點這裡查看 →` : '';
  stepHint.onclick = () => openNotebook('requirements');

  $('requirements-empty-hint').classList.toggle('hidden', hasContent);
  $('requirements-used-in').classList.add('hidden');

  const ambiguityEl = $('requirement-ambiguities-tab');
  ambiguityEl.textContent = requirementAmbiguities.length
    ? `需要人工確認：${requirementAmbiguities.join('；')}` : '';
  ambiguityEl.classList.toggle('hidden', requirementAmbiguities.length === 0);

  const table = $('requirements-table');
  table.classList.toggle('hidden', parsedRequirements.length === 0);
  $('requirements-table-body').innerHTML = buildRequirementRows(parsedRequirements);
}

function switchToRequirementsTab() {
  if ($('test-layout').classList.contains('hidden')) return;
  openNotebook('requirements');
}

// ── 實驗筆記：從下方滑入、只蓋住下半部的彈窗；右側書籤切換「需求」「版本」 ──
let notebookPage = 'requirements';
let notebookOpen = false;
let notebookQuiet = false; // 開啟環境等「載入既有內容」時不跳「新增」提示
let notebookBaseline = { env: undefined, requirements: 0, versions: 0 };
let notebookPeekTimer = null;

function openNotebook(page) {
  if (page) notebookPage = page;
  notebookOpen = true;
  renderNotebook();
  refreshVersionCompareIfLive(); // 「與目前程式碼」：打開時以最新的編輯內容比較
}
function closeNotebook() {
  notebookOpen = false;
  renderNotebook();
}
function renderNotebook() {
  const sheet = $('notebook-sheet');
  const head = document.querySelector('.test-screen-code .code-panel-header');
  if (head && head.offsetHeight) sheet.style.setProperty('--notebook-top', `calc(${head.offsetHeight}px + .6rem)`);
  sheet.classList.toggle('is-open', notebookOpen);
  sheet.classList.remove('is-peek');
  sheet.inert = !notebookOpen;
  sheet.setAttribute('aria-hidden', String(!notebookOpen));
  $('btn-notebook').setAttribute('aria-expanded', String(notebookOpen));
  $('btn-notebook').classList.toggle('active', notebookOpen);
  $('notebook-title').textContent = notebookPage === 'versions' ? '版本歷程' : '需求';
  $('code-pane-requirements').classList.toggle('hidden', notebookPage !== 'requirements');
  $('code-pane-versions').classList.toggle('hidden', notebookPage !== 'versions');
  document.querySelectorAll('.notebook-bookmark').forEach((b) => {
    b.classList.toggle('active', b.dataset.notebookPage === notebookPage);
  });
}

// 書籤與按鈕上的數量；同一個環境裡數量變多時，筆記本從下方探出一小截提示
function updateNotebookCounts() {
  const counts = { requirements: parsedRequirements.length, versions: currentEnvVersions.length };
  $('notebook-count-requirements').textContent = counts.requirements || '';
  $('notebook-count-versions').textContent = counts.versions || '';
  const total = counts.requirements + counts.versions;
  $('notebook-badge').textContent = total;
  $('notebook-badge').hidden = !total;

  if (notebookQuiet || notebookBaseline.env !== currentEnvId) {
    notebookBaseline = { env: currentEnvId, ...counts };
    return;
  }
  const added = [];
  if (counts.requirements > notebookBaseline.requirements) added.push(['requirements', `新增 ${counts.requirements - notebookBaseline.requirements} 條需求`]);
  if (counts.versions > notebookBaseline.versions) added.push(['versions', `新增 ${counts.versions - notebookBaseline.versions} 個版本`]);
  notebookBaseline = { env: currentEnvId, ...counts };
  if (added.length) peekNotebook(added[0][0], added.map((a) => a[1]).join('、'));
}
function resetNotebookBaseline() {
  notebookBaseline = { env: currentEnvId, requirements: parsedRequirements.length, versions: currentEnvVersions.length };
}

function peekNotebook(page, message) {
  const badge = $('notebook-badge');
  badge.classList.remove('is-pulse');
  void badge.offsetWidth;
  badge.classList.add('is-pulse');
  if (notebookOpen) return;
  notebookPage = page;
  renderNotebook();
  const sheet = $('notebook-sheet');
  $('notebook-peek').textContent = `${message}　點此查看`;
  sheet.classList.add('is-peek');
  sheet.inert = false; // 提示條要能點
  clearTimeout(notebookPeekTimer);
  notebookPeekTimer = setTimeout(() => {
    sheet.classList.remove('is-peek');
    sheet.inert = !notebookOpen;
  }, 2800);
}

$('btn-notebook').onclick = () => (notebookOpen ? closeNotebook() : openNotebook());
$('btn-notebook-close').onclick = closeNotebook;
$('notebook-peek').onclick = () => openNotebook();
document.querySelectorAll('.notebook-bookmark').forEach((b) => {
  b.onclick = () => {
    // 點目前這頁的書籤＝收起；點另一頁＝翻過去（未開啟時直接打開到那頁）
    if (notebookOpen && b.dataset.notebookPage === notebookPage) closeNotebook();
    else openNotebook(b.dataset.notebookPage);
  };
});
document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape' && notebookOpen) closeNotebook();
});

async function refreshRequirementVersionsPicker(envId) {
  const picker = $('requirements-version-picker');
  const aiPicker = $('requirement-ai-history-picker');
  try {
    const resp = await fetch(appUrl(`/api/environments/${envId}/requirement-versions`));
    const versions = await resp.json();
    if (!resp.ok) throw new Error(versions.detail || '載入需求版本失敗');
    picker.innerHTML = '';
    const latestOpt = document.createElement('option');
    latestOpt.value = '';
    latestOpt.textContent = '目前';
    picker.appendChild(latestOpt);
    versions.slice().reverse().forEach((v) => {
      const opt = document.createElement('option');
      opt.value = v.id;
      opt.textContent = fmtTime(v.created_at);
      picker.appendChild(opt);
    });
    picker.value = '';
    aiPicker.innerHTML = '<option value="">歷史需求…</option>';
    versions.slice().reverse().forEach((v) => {
      const opt = document.createElement('option');
      opt.value = v.id;
      opt.textContent = fmtTime(v.created_at);
      aiPicker.appendChild(opt);
    });
    aiPicker.disabled = versions.length === 0;
    aiPicker.value = '';
  } catch (err) {
    picker.innerHTML = '<option value="">目前</option>';
    aiPicker.innerHTML = '<option value="">歷史需求…</option>';
    aiPicker.disabled = true;
  }
}

async function onRequirementsVersionPicked() {
  const picker = $('requirements-version-picker');
  const rvId = picker.value;
  if (!rvId) {
    renderParsedRequirements();
    return;
  }
  $('requirements-used-in').textContent = '載入中…';
  $('requirements-used-in').classList.remove('hidden');
  try {
    const resp = await fetch(appUrl(`/api/environments/${currentEnvId}/requirement-versions/${rvId}`));
    const data = await resp.json();
    if (!resp.ok) throw new Error(data.detail || '載入失敗');
    $('requirements-empty-hint').classList.add('hidden');
    $('requirement-ambiguities-tab').classList.add('hidden');
    const table = $('requirements-table');
    table.classList.toggle('hidden', data.requirements.length === 0);
    $('requirements-table-body').innerHTML = buildRequirementRows(data.requirements);
    const usedIn = data.used_in_versions || [];
    $('requirements-used-in').textContent = usedIn.length
      ? '這個需求版本被使用於程式碼版本：' + usedIn.map((v) => v.source_hash.slice(0, 8)).join('、')
      : '這個需求版本目前沒有任何執行紀錄使用過（還沒有一次執行是在它生效期間送出的）。';
  } catch (err) {
    $('requirements-used-in').textContent = `載入失敗：${err.message}`;
  }
}
$('requirements-version-picker').addEventListener('change', onRequirementsVersionPicked);

$('requirement-ai-history-picker').addEventListener('change', async () => {
  const picker = $('requirement-ai-history-picker');
  const rvId = picker.value;
  if (!rvId || !currentEnvId) return;
  const errEl = $('suggest-params-error');
  errEl.classList.add('hidden');
  try {
    const resp = await fetch(appUrl(`/api/environments/${currentEnvId}/requirement-versions/${rvId}`));
    const data = await resp.json();
    if (!resp.ok) throw new Error(data.detail || '載入歷史需求失敗');
    applyEnvironmentConfigToParamTable({
      domain_context:data.domain_context || '',
      parsed_requirements:data.requirements || [],
      domain_types:data.domain_types || {},
      domain_bounds:data.domain_bounds || {},
    });
    $('requirements-version-picker').value = rvId;
    await onRequirementsVersionPicked();
    saveRequirementDraft();
  } catch (err) {
    errEl.textContent = err.message;
    errEl.classList.remove('hidden');
  }
});

function show(id) { $(id).classList.remove('hidden'); }
function hide(id) { $(id).classList.add('hidden'); }

const PY_KEYWORDS = new Set([
  'False', 'None', 'True', 'and', 'as', 'assert', 'async', 'await', 'break',
  'class', 'continue', 'def', 'del', 'elif', 'else', 'except', 'finally',
  'for', 'from', 'global', 'if', 'import', 'in', 'is', 'lambda', 'nonlocal',
  'not', 'or', 'pass', 'raise', 'return', 'try', 'while', 'with', 'yield',
]);

const PY_BUILTINS = new Set([
  'int', 'float', 'bool', 'str', 'list', 'dict', 'tuple', 'set', 'frozenset',
  'bytes', 'complex', 'len', 'range', 'print', 'type', 'isinstance',
  'enumerate', 'zip', 'map', 'filter', 'sorted', 'sum', 'min', 'max', 'abs',
  'round', 'open', 'super', 'object', 'self',
]);

const PY_OPERATORS_2 = ['->', '==', '!=', '<=', '>=', '**', '//', '+=', '-=', '*=', '/=', ':='];
const PY_OPERATORS_1 = '+-*/%=<>:';

function escapeHtml(s) {
  return s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
}

function highlightPython(code, emphasizeNames, probes, infeasibleConditions) {
  const out = [];
  let i = 0;
  const n = code.length;
  const insertAt = new Map();
  if (probes && probes.length) {
    const lineStarts = [0];
    for (let k = 0; k < code.length; k++) {
      if (code[k] === '\n') lineStarts.push(k + 1);
    }
    probes.forEach((probe) => {
      const lineNo = Number(probe.line_no);
      const col = Number(probe.col_offset);
      if (!Number.isInteger(lineNo) || lineNo < 1 || lineNo > lineStarts.length) return;
      if (!Number.isInteger(col) || col < 0) return;
      const idx = lineStarts[lineNo - 1] + col;
      const infeasible = infeasibleConditions && infeasibleConditions.has(probe.condition_id);
      const tag = `<span class="instrumentation-tag${infeasible ? ' infeasible' : ''}" data-condition-id="${escapeHtml(probe.condition_id)}" title="${escapeHtml(probe.expression || '')}">${escapeHtml(probe.condition_id)}</span>`;
      if (!insertAt.has(idx)) insertAt.set(idx, []);
      insertAt.get(idx).push(tag);
    });
  }
  while (i < n) {
    if (insertAt.has(i)) out.push(...insertAt.get(i));
    const ch = code[i];
    if (ch === '#') {
      let j = i;
      while (j < n && code[j] !== '\n') j++;
      out.push(`<span class="tok-comment">${escapeHtml(code.slice(i, j))}</span>`);
      i = j;
      continue;
    }
    if (ch === '"' || ch === "'") {
      const triple = code.slice(i, i + 3) === ch.repeat(3);
      const quote = triple ? ch.repeat(3) : ch;
      let j = i + quote.length;
      while (j < n) {
        if (code[j] === '\\') { j += 2; continue; }
        if (code.slice(j, j + quote.length) === quote) { j += quote.length; break; }
        j++;
      }
      out.push(`<span class="tok-string">${escapeHtml(code.slice(i, j))}</span>`);
      i = j;
      continue;
    }
    if (ch === '@' && (i === 0 || code[i - 1] === '\n')) {
      let j = i;
      while (j < n && code[j] !== '\n') j++;
      out.push(`<span class="tok-decorator">${escapeHtml(code.slice(i, j))}</span>`);
      i = j;
      continue;
    }
    if (/[0-9]/.test(ch)) {
      let j = i;
      while (j < n && /[0-9a-fA-Fx.jJeE_]/.test(code[j])) j++;
      out.push(`<span class="tok-number">${escapeHtml(code.slice(i, j))}</span>`);
      i = j;
      continue;
    }
    if (/[A-Za-z_]/.test(ch)) {
      let j = i;
      while (j < n && /[A-Za-z0-9_]/.test(code[j])) j++;
      const word = code.slice(i, j);
      if (PY_KEYWORDS.has(word)) {
        out.push(`<span class="tok-keyword">${word}</span>`);
      } else if (PY_BUILTINS.has(word)) {
        out.push(`<span class="tok-builtin">${word}</span>`);
      } else if (emphasizeNames && emphasizeNames.has(word)) {
        out.push(`<span class="tok-param">${word}</span>`);
      } else {
        out.push(word);
      }
      i = j;
      continue;
    }
    const two = code.slice(i, i + 2);
    if (PY_OPERATORS_2.includes(two)) {
      out.push(`<span class="tok-op">${escapeHtml(two)}</span>`);
      i += 2;
      continue;
    }
    if (PY_OPERATORS_1.includes(ch)) {
      out.push(`<span class="tok-op">${escapeHtml(ch)}</span>`);
      i++;
      continue;
    }
    out.push(escapeHtml(ch));
    i++;
  }
  return out.join('');
}

function updateCodeLineNumbers() {
  const lineCount = $('source-code').value.split('\n').length;
  const nums = [];
  for (let i = 1; i <= lineCount; i++) nums.push(i);
  $('code-linenos').textContent = nums.join('\n');
}

function updateCodeHighlight() {
  $('code-highlight').innerHTML = highlightPython($('source-code').value) + '\n';
}

function refreshCodeEditor() {
  updateCodeLineNumbers();
  updateCodeHighlight();
}

function syncCodeScroll() {
  const top = $('source-code').scrollTop;
  $('code-linenos').scrollTop = top;
  $('code-highlight').scrollTop = top;
  $('code-highlight').scrollLeft = $('source-code').scrollLeft;
}

function setSourceCode(value) {
  $('source-code').value = value;
  refreshCodeEditor();
  $('source-code').scrollTop = 0;
  $('source-code').scrollLeft = 0;
  syncCodeScroll();
  scheduleDraftAnalyze();
}

// ── 製片：自動分析原始碼，把每個頂層函式以虛線框標出「可蓋蓋玻片的範圍」，點一下即鎖定 ──
let draftAnalysis = null;   // { source, data, ranges:[{idx,name,start,end}] }
let draftAnalyzeTimer = null;
let draftAnalyzeSeq = 0;

function setCodeAnalyzeStatus(text, kind = 'hint') {
  const el = $('code-analyze-status');
  el.textContent = text;
  el.title = text;
  el.dataset.kind = kind;
  el.hidden = !text;
}

function draftFunctionRanges(source, functions) {
  return functions
    .map((f, idx) => ({ idx, name: f.name, ...(findFunctionLineRange(source, f.name) || {}) }))
    .filter((r) => r.start !== undefined);
}

function scheduleDraftAnalyze() {
  clearTimeout(draftAnalyzeTimer);
  // 打字時先用舊的函式名稱即時重算位置，虛線框不會閃爍；真正的分析等停手後再送
  if (draftAnalysis) {
    draftAnalysis.ranges = draftFunctionRanges($('source-code').value, draftAnalysis.data.functions);
    renderFuncSlots();
  }
  draftAnalyzeTimer = setTimeout(runDraftAnalyze, 600);
}

async function runDraftAnalyze() {
  clearTimeout(draftAnalyzeTimer);
  const source = $('source-code').value;
  const seq = ++draftAnalyzeSeq;
  if (!source.trim()) {
    draftAnalysis = null;
    renderFuncSlots();
    setCodeAnalyzeStatus('');
    return null;
  }
  try {
    const resp = await fetch(appUrl('/api/analyze'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ source_code: source.trim() }),
    });
    const data = await resp.json();
    if (seq !== draftAnalyzeSeq || source !== $('source-code').value) return null; // 已有更新的內容
    if (!resp.ok) throw new Error(data.detail || '分析失敗');
    draftAnalysis = { source, data, ranges: draftFunctionRanges(source, data.functions) };
    renderFuncSlots();
    setCodeAnalyzeStatus(draftAnalysis.ranges.length ? `找到 ${draftAnalysis.ranges.length} 個函式` : '');
    return draftAnalysis;
  } catch (err) {
    if (seq !== draftAnalyzeSeq) return null;
    draftAnalysis = null;
    renderFuncSlots();
    // 沒有函式不算錯誤（照樣可以儲存），只有語法錯誤等才用紅字
    if (err.message.startsWith('找不到任何')) setCodeAnalyzeStatus('沒有可測試的函式');
    else setCodeAnalyzeStatus(err.message, 'error');
    return null;
  }
}

function renderFuncSlots() {
  buildFuncSlots($('func-slots'), $('func-gutter'), draftAnalysis ? draftAnalysis.ranges : [], {
    onPick: (r) => lockFunctionFromSlot(r.name),
  });
  positionFuncSlots();
}

// 共用：程式碼上畫虛線框（可蓋範圍），行號欄的 def 那一行放一個玻片標記：
// 點標記＝選擇；已選取的函式標記變實心，點它＝移除選擇
function buildFuncSlots(slotLayer, gutterLayer, ranges, { onPick, selectedIdx = null, onRemove = null }) {
  slotLayer.innerHTML = '';
  gutterLayer.innerHTML = '';
  ranges.forEach((r) => {
    const selected = r.idx === selectedIdx;
    let slot = null;
    if (!selected) { // 已選取的函式由蓋玻片本身表示，不再畫虛線
      slot = document.createElement('div');
      slot.className = 'func-slot';
      slot.dataset.start = r.start;
      slot.dataset.end = r.end;
      slotLayer.appendChild(slot);
    }
    const mark = document.createElement('button');
    mark.type = 'button';
    mark.className = `func-gutter-mark${selected ? ' is-selected' : ''}`;
    mark.dataset.start = r.start;
    const label = selected ? `移除選擇：${r.name}` : `選擇 ${r.name} 作為測試對象`;
    mark.title = label;
    mark.setAttribute('aria-label', label);
    mark.onclick = () => (selected ? onRemove?.() : onPick(r));
    if (slot) {
      mark.onpointerenter = () => slot.classList.add('is-preview');
      mark.onpointerleave = () => slot.classList.remove('is-preview');
    }
    gutterLayer.appendChild(mark);
  });
}

function positionFuncSlots() {
  positionSlotsIn($('func-slots'), $('func-gutter'), $('code-highlight'), $('source-code'));
}

function positionSlotsIn(slotLayer, gutterLayer, highlightEl, scrollEl) {
  const slots = slotLayer.querySelectorAll('.func-slot');
  const marks = gutterLayer.querySelectorAll('.func-gutter-mark');
  if (!slots.length && !marks.length) return;
  const cs = getComputedStyle(highlightEl);
  const lineHeight = parseFloat(cs.lineHeight);
  const paddingTop = parseFloat(cs.paddingTop);
  const scrollTop = scrollEl.scrollTop;
  slots.forEach((slot) => {
    const start = Number(slot.dataset.start);
    const end = Number(slot.dataset.end);
    slot.style.top = `${paddingTop + start * lineHeight - scrollTop}px`;
    slot.style.height = `${(end - start + 1) * lineHeight}px`;
  });
  marks.forEach((mark) => {
    mark.style.top = `${paddingTop + Number(mark.dataset.start) * lineHeight - scrollTop}px`;
    mark.style.height = `${lineHeight}px`;
  });
}

async function lockFunctionFromSlot(funcName) {
  if (currentStep === 4 || currentStep === 4.5) return; // 生成進行中不換對象
  const current = $('source-code').value;
  const fresh = draftAnalysis && draftAnalysis.source === current ? draftAnalysis : await runDraftAnalyze();
  if (!fresh) return;
  const idx = fresh.data.functions.findIndex((f) => f.name === funcName);
  if (idx < 0) return;
  analyzeResult = fresh.data;
  selectedFuncIdx = idx;
  lockCurrentSourceCode(current.trim());
  renderStep1FuncPicker();
  renderConfigStep();
  highlightLockedFunction(funcName);
  // 蓋上後進入「實驗設定」：右側箭頭即可前往，但不自動移動鏡頭，讓蓋玻片落下的動畫看得到
  currentStep = 2;
  renderStepper();
}

// 已蓋上蓋玻片時，其他函式仍顯示虛線框，點「選擇」直接把蓋玻片換過去
function renderLockedFuncSlots() {
  const ranges = analyzeResult && lockedSourceCode
    ? draftFunctionRanges(lockedSourceCode, analyzeResult.functions)
    : [];
  buildFuncSlots($('func-slots-locked'), $('func-gutter-locked'), ranges, {
    onPick: (r) => switchSelectedFunction(r.idx),
    selectedIdx: selectedFuncIdx,
    onRemove: removeFunctionSelection,
  });
  positionLockedFuncSlots();
}
function positionLockedFuncSlots() {
  positionSlotsIn($('func-slots-locked'), $('func-gutter-locked'), $('code-highlight-locked'), $('source-code-locked'));
}
function switchSelectedFunction(idx) {
  if (currentStep === 4 || currentStep === 4.5) return; // 生成進行中不換對象
  selectedFuncIdx = idx;
  renderStep1FuncPicker();
  renderConfigStep();
  highlightLockedFunction(analyzeResult.functions[idx].name);
  currentStep = 2;
  renderStepper();
}

// 行號欄（含函式標記）本身不能捲動：把滾輪轉給旁邊的程式碼
[['code-linenos', 'source-code'], ['func-gutter', 'source-code'],
 ['code-linenos-locked', 'source-code-locked'], ['func-gutter-locked', 'source-code-locked']].forEach(([from, to]) => {
  $(from).addEventListener('wheel', (e) => {
    e.preventDefault();
    $(to).scrollBy({ top: e.deltaY, left: e.deltaX });
  }, { passive: false });
});

$('source-code').addEventListener('input', refreshCodeEditor);
$('source-code').addEventListener('input', scheduleDraftAnalyze);
$('source-code').addEventListener('scroll', syncCodeScroll);
$('source-code').addEventListener('scroll', positionFuncSlots);
window.addEventListener('resize', positionFuncSlots);
refreshCodeEditor();

$('source-code').addEventListener('keydown', (e) => {
  if (e.key !== 'Tab') return;
  e.preventDefault();
  const ta = e.target;
  const { selectionStart: start, selectionEnd: end, value } = ta;
  const multiLine = value.slice(start, end).includes('\n');

  if (!e.shiftKey && !multiLine) {
    ta.setRangeText('    ', start, end, 'end');
  } else {
    const lineStart = value.lastIndexOf('\n', start - 1) + 1;
    let lineEnd = end === start ? value.indexOf('\n', end) : value.indexOf('\n', end - 1);
    if (lineEnd === -1) lineEnd = value.length;
    const lines = value.slice(lineStart, lineEnd).split('\n');
    let firstLineDelta = 0;
    const newLines = lines.map((line, i) => {
      if (e.shiftKey) {
        const removed = line.match(/^( {1,4}|\t)/);
        if (i === 0) firstLineDelta = removed ? -removed[0].length : 0;
        return removed ? line.slice(removed[0].length) : line;
      }
      if (i === 0) firstLineDelta = 4;
      return '    ' + line;
    });
    const newBlock = newLines.join('\n');
    ta.setRangeText(newBlock, lineStart, lineEnd, 'select');
    ta.selectionStart = Math.max(lineStart, start + firstLineDelta);
    ta.selectionEnd = lineStart + newBlock.length;
  }
  ta.dispatchEvent(new Event('input', { bubbles: true }));
});

let lockedSourceCode = null;
let codeTab = 'edit';
let lastPrimaryCodeTab = 'edit';

function setTestScreenFocus(target) {
  const layout = $('test-layout');
  layout.classList.remove('is-parallaxing');
  const focus = ['code', 'control', 'report'].includes(target) ? target : 'control';
  layout.dataset.focus = focus;
  const codeSwitch = $('test-screen-switch-code');
  const reportSwitch = $('test-screen-switch-report');
  const codeIsActive = focus === 'code';
  const reportIsActive = focus === 'report';
  codeSwitch.classList.toggle('is-hidden', codeIsActive);
  reportSwitch.classList.toggle('is-hidden', reportIsActive);
  const leftTarget = reportIsActive ? 'control' : 'code';
  const rightTarget = codeIsActive ? 'control' : 'report';
  codeSwitch.dataset.targetScreen = leftTarget;
  reportSwitch.dataset.targetScreen = rightTarget;
  codeSwitch.setAttribute('aria-label', leftTarget === 'control' ? '返回設定區' : '切換至程式碼區');
  reportSwitch.setAttribute('aria-label', rightTarget === 'control' ? '返回設定區' : '切換至測試報告');
}

function switchCodeTab(tab) {
  codeTab = tab;
  const isReport = tab === 'report';
  if (isReport) goToStep(5);
  else lastPrimaryCodeTab = tab;
  const visibleCodeTab = isReport ? lastPrimaryCodeTab : tab;
  const wasCovered = !$('code-pane-locked').classList.contains('hidden');
  // 「原始碼」分頁在蓋上蓋玻片時也算選取中：蓋玻片只是蓋在原始碼上
  $('code-tab-edit').classList.toggle('active', (visibleCodeTab === 'edit' || visibleCodeTab === 'locked') && !isReport);
  $('code-pane-edit').classList.toggle('hidden', visibleCodeTab !== 'edit');
  $('code-pane-locked').classList.toggle('hidden', visibleCodeTab !== 'locked');
  const covered = visibleCodeTab === 'locked';
  const coverBtn = $('btn-cover-toggle');
  coverBtn.classList.toggle('hidden', !lockedSourceCode);
  coverBtn.classList.toggle('active', covered);
  coverBtn.setAttribute('aria-pressed', String(covered));
  const coverLabel = covered ? '回到原始碼' : '鎖定待測函式';
  coverBtn.setAttribute('aria-label', coverLabel);
  coverBtn.title = coverLabel;
  if (covered && !wasCovered) requestAnimationFrame(() => playCoverSlip('is-landing'));
  if (isReport) setTestScreenFocus('report');
}

// ── 蓋玻片：送出分析後，待測函式範圍蓋上一片蓋玻片（＝鎖定、進入測試） ──
function playCoverSlip(kind) {
  const slip = $('func-highlight-locked').querySelector('.band');
  if (!slip) return false;
  slip.classList.remove('is-landing', 'is-lifting');
  void slip.offsetWidth; // 重新觸發動畫
  slip.classList.add(kind);
  return true;
}
function liftCoverSlip() {
  const reduce = matchMedia('(prefers-reduced-motion: reduce)').matches;
  if (reduce || !playCoverSlip('is-lifting')) { switchCodeTab('edit'); return; }
  setTimeout(() => { if (codeTab === 'locked') switchCodeTab('edit'); }, 320);
}
function removeFunctionSelection() {
  if (currentStep === 4 || currentStep === 4.5) return; // 生成進行中不可移除
  const done = () => {
    lockedSourceCode = null;
    lockedHighlightRange = null;
    $('func-highlight-locked').innerHTML = '';
    $('func-slots-locked').innerHTML = ''; $('func-gutter-locked').innerHTML = '';
    goToStep(1); // 回到製片：可編輯的原始碼，蓋玻片按鈕隱藏
  };
  const reduce = matchMedia('(prefers-reduced-motion: reduce)').matches;
  if (reduce || !playCoverSlip('is-lifting')) done();
  else setTimeout(done, 320);
}
$('btn-cover-toggle').onclick = () => {
  if (codeTab === 'locked') liftCoverSlip();
  else switchCodeTab('locked');
};

document.querySelectorAll('#test-layout [data-test-screen]').forEach((screen) => {
  screen.addEventListener('pointerdown', () => {
    setTestScreenFocus(screen.dataset.testScreen);
  });
});
document.querySelectorAll('#test-layout [data-target-screen]').forEach((button) => {
  button.addEventListener('click', () => {
    setTestScreenFocus(button.dataset.targetScreen);
  });
});

const testWorkspace = $('test-layout');
let testWorkspaceParallaxFrame = 0;
function setTestWorkspaceParallax(nx = 0, ny = 0) {
  testWorkspace.style.setProperty('--test-parallax-x', `${(nx * .42).toFixed(4)}rem`);
  testWorkspace.style.setProperty('--test-parallax-y', `${(ny * .24).toFixed(4)}rem`);
  testWorkspace.style.setProperty('--test-parallax-yaw', `${(nx * .55).toFixed(4)}deg`);
  testWorkspace.style.setProperty('--test-parallax-pitch', `${(-ny * .34).toFixed(4)}deg`);
}
testWorkspace.addEventListener('pointermove', (event) => {
  if (!matchMedia('(pointer:fine)').matches) return;
  const rect = testWorkspace.getBoundingClientRect();
  const nx = ((event.clientX - rect.left) / rect.width - .5) * 2;
  const ny = ((event.clientY - rect.top) / rect.height - .5) * 2;
  cancelAnimationFrame(testWorkspaceParallaxFrame);
  testWorkspaceParallaxFrame = requestAnimationFrame(() => {
    testWorkspace.classList.add('is-parallaxing');
    setTestWorkspaceParallax(nx, ny);
  });
});
testWorkspace.addEventListener('pointerleave', () => {
  cancelAnimationFrame(testWorkspaceParallaxFrame);
  testWorkspace.classList.remove('is-parallaxing');
  setTestWorkspaceParallax();
});

// 匯入區在三個面板上方：開啟時鏡頭上移（面板與玻片往下滑出）
function toggleImportPopover(forceOpen) {
  const layout = $('test-layout');
  const willOpen = forceOpen !== undefined ? forceOpen : !layout.classList.contains('is-importing');
  layout.classList.toggle('is-importing', willOpen);
  $('btn-import-toggle').classList.toggle('active', willOpen);
  // 底部導航方塊在匯入時變成向下的返回箭頭
  if (willOpen) { collapseLandingDestinationNav(); placeImportSourceLink(); }
  $('landing-destination-cube').setAttribute('aria-label', willOpen ? '返回程式碼' : '展開目的地選單');
  // 畫面外的區塊不可取得焦點，否則瀏覽器會捲動版面把它拉回來
  $('import-popover').inert = !willOpen;
  layout.querySelector('.test-screen-track').inert = willOpen;
  $('code-slide-drawer').inert = willOpen;
}
$('btn-import-close').onclick = () => toggleImportPopover(false);

// 載入的程式碼先放在中間的玻片上預覽，按「確定」才寫入程式區
let pendingImport = null;
function setPendingImport(code, label) {
  pendingImport = { code, label };
  $('import-slide-code').textContent = code;
  $('import-slide-code').hidden = false;
  $('import-slide-code').scrollTop = 0;
  $('import-slide-empty').hidden = true;
  // 檔名直接寫在玻片右側的標籤條上（轉 90 度）
  $('import-slide').dataset.label = label;
  $('import-filename').textContent = '';
  $('btn-import-confirm').disabled = false;
}
function clearPendingImport() {
  pendingImport = null;
  $('import-slide-code').textContent = '';
  $('import-slide-code').hidden = true;
  $('import-slide-empty').hidden = false;
  $('import-slide').dataset.label = '';
  $('import-filename').textContent = '';
  $('btn-import-confirm').disabled = true;
}

// 確定：鏡頭往下回到程式區，玻片同時飛到程式編輯區的位置後淡出，由編輯器接手
let placingTimer = 0;
function placeImportedSlide() {
  const layout = $('test-layout');
  if (!layout.classList.contains('is-importing')) return;
  const slide = $('import-slide');
  const stage = $('import-popover').getBoundingClientRect();
  const s = slide.getBoundingClientRect();
  const e = $('code-pane-edit').getBoundingClientRect();
  // 改成以匯入區為基準的絕對定位，從目前位置／大小過渡到程式編輯區；
  // 匯入區和程式區會一起移動同樣的距離，所以目標就是兩者目前在畫面上的相對位置。
  // 用位置與寬高過渡而不是 scale，程式碼文字才不會被拉扁
  const box = (r) => ({ left:`${r.left - stage.left}px`, top:`${r.top - stage.top}px`, width:`${r.width}px`, height:`${r.height}px` });
  Object.assign(slide.style, { position:'absolute', gridArea:'auto', margin:'0' }, box(s));
  void slide.offsetWidth;
  clearTimeout(placingTimer);
  layout.classList.add('is-placing');
  Object.assign(slide.style, box(e));
  toggleImportPopover(false);
  // 匯入區已移出畫面，此時才復位，玻片清空不會被看到
  placingTimer = setTimeout(() => {
    layout.classList.remove('is-placing');
    slide.removeAttribute('style');
    clearPendingImport();
  }, 950);
}
$('btn-import-confirm').onclick = () => {
  if (!pendingImport) return;
  sourceLabel = pendingImport.label; // 沒選函式就儲存時，新環境用這個檔名命名
  setSourceCode(pendingImport.code);
  placeImportedSlide();
};
document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape' && $('test-layout').classList.contains('is-importing')) toggleImportPopover(false);
});

function updateLockedCodeLineNumbers() {
  const lineCount = $('source-code-locked').value.split('\n').length;
  const nums = [];
  for (let i = 1; i <= lineCount; i++) nums.push(i);
  $('code-linenos-locked').textContent = nums.join('\n');
}

function getCurrentParamNames() {
  if (!analyzeResult) return null;
  const fn = analyzeResult.functions[selectedFuncIdx];
  return fn ? new Set(Object.keys(fn.param_types)) : null;
}

function refreshLockedCodeEditor() {
  updateLockedCodeLineNumbers();
  const infeasibleConditions = new Set(
    Object.values(vizReplay.state.obligations)
      .filter((o) => o.status === 'infeasible')
      .map((o) => o.condition_id),
  );
  $('code-highlight-locked').innerHTML = highlightPython(
    $('source-code-locked').value, getCurrentParamNames(), vizReplay.state.instrumentedProbes, infeasibleConditions,
  ) + '\n';
}

function lockCurrentSourceCode(source) {
  lockedSourceCode = source;
  $('source-code-locked').value = source;
  refreshLockedCodeEditor();
  lockedHighlightRange = null;
  $('func-highlight-locked').innerHTML = '';
  $('func-slots-locked').innerHTML = ''; $('func-gutter-locked').innerHTML = '';
  $('source-code-locked').scrollTop = 0;
  $('source-code-locked').scrollLeft = 0;
  switchCodeTab('locked');
}

function setLockedScrollTop(top) {
  $('source-code-locked').scrollTop = top;
  $('code-linenos-locked').scrollTop = top;
  $('code-highlight-locked').scrollTop = top;
}

$('source-code-locked').addEventListener('scroll', () => {
  setLockedScrollTop($('source-code-locked').scrollTop);
  $('code-highlight-locked').scrollLeft = $('source-code-locked').scrollLeft;
  repositionLockedHighlightBand();
  positionLockedFuncSlots();
  renderExecutedLines(vizReplay.state.executedLines);
});

function updateActiveProbeHighlight(touchedConditionIds) {
  const container = $('code-highlight-locked');
  if (!container) return;
  const touched = new Set(touchedConditionIds || []);
  container.querySelectorAll('.instrumentation-tag').forEach((el) => {
    el.classList.toggle('active', touched.has(el.dataset.conditionId));
  });
}

function computeLiveFocusConditionId(state) {
  if (state.stage === 'instrumentation' && state.instrumentedCondition) {
    return state.instrumentedCondition.condition_id || null;
  }
  const active = state.obligations[state.activeObligationId];
  return (active && active.status === 'active') ? (active.condition_id || null) : null;
}

function updateLiveFocusHighlight(conditionId) {
  const container = $('code-highlight-locked');
  if (!container) return;
  container.querySelectorAll('.instrumentation-tag').forEach((el) => {
    el.classList.toggle('live-focus', !!conditionId && el.dataset.conditionId === conditionId);
  });
}

let _executedLinesSignature = '';
let _executedLinesAnimTimers = [];

function clearExecutedLinesAnim() {
  _executedLinesAnimTimers.forEach(clearTimeout);
  _executedLinesAnimTimers = [];
}

function appendExecutedLineMark(lineNo) {
  const layer = $('execution-highlight-locked');
  if (!layer) return;
  const { lineHeight, paddingTop } = getLockedCodeMetrics();
  const scrollTop = $('source-code-locked').scrollTop;
  const top = paddingTop + (lineNo - 1) * lineHeight - scrollTop;
  const div = document.createElement('div');
  div.className = 'line';
  div.dataset.lineNo = String(lineNo);
  div.style.top = `${top}px`;
  div.style.height = `${lineHeight}px`;
  div.title = `執行第 ${lineNo} 行`;
  layer.appendChild(div);
}

function repositionExecutedLineMarks() {
  const layer = $('execution-highlight-locked');
  if (!layer) return;
  const { lineHeight, paddingTop } = getLockedCodeMetrics();
  const scrollTop = $('source-code-locked').scrollTop;
  layer.querySelectorAll('.line').forEach((el) => {
    const lineNo = Number(el.dataset.lineNo);
    el.style.top = `${paddingTop + (lineNo - 1) * lineHeight - scrollTop}px`;
  });
}

function renderExecutedLines(lineNumbers) {
  const layer = $('execution-highlight-locked');
  if (!layer) return;
  const lines = [...new Set((lineNumbers || []).map(Number)
    .filter((n) => Number.isInteger(n) && n > 0))];
  const signature = lines.join(',');
  if (signature === _executedLinesSignature) {
    repositionExecutedLineMarks();
    return;
  }
  _executedLinesSignature = signature;
  clearExecutedLinesAnim();
  layer.innerHTML = '';
  if (!lines.length) return;
  const STEP_MS = 70;
  lines.forEach((lineNo, i) => {
    _executedLinesAnimTimers.push(setTimeout(() => appendExecutedLineMark(lineNo), i * STEP_MS));
  });
}


let lockedHighlightRange = null;

function getLockedCodeMetrics() {
  const cs = getComputedStyle($('code-highlight-locked'));
  return { lineHeight: parseFloat(cs.lineHeight), paddingTop: parseFloat(cs.paddingTop), paddingLeft: parseFloat(cs.paddingLeft) };
}

function findFunctionLineRange(source, funcName) {
  const lines = source.split('\n');
  const escaped = funcName.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  const defRe = new RegExp(`^def\\s+${escaped}\\s*\\(`);
  let defLine = -1;
  for (let i = 0; i < lines.length; i++) {
    if (defRe.test(lines[i])) { defLine = i; break; }
  }
  if (defLine === -1) return null;
  let start = defLine;
  while (start > 0 && /^@/.test(lines[start - 1])) start--;
  let end = lines.length - 1;
  for (let i = defLine + 1; i < lines.length; i++) {
    if (/^(def |class |@)/.test(lines[i])) { end = i - 1; break; }
  }
  while (end > start && lines[end].trim() === '') end--;
  return { start, end };
}

function repositionLockedHighlightBand() {
  const layer = $('func-highlight-locked');
  if (!lockedHighlightRange) {
    layer.innerHTML = '';
    return;
  }
  let band = layer.querySelector('.band');
  if (!band) {
    band = document.createElement('div');
    band.className = 'band cover-slip';
    band.addEventListener('animationend', () => band.classList.remove('is-landing'));
    layer.innerHTML = '';
    layer.appendChild(band);
  }
  const { lineHeight, paddingTop } = getLockedCodeMetrics();
  const scrollTop = $('source-code-locked').scrollTop;
  band.style.top = `${paddingTop + lockedHighlightRange.start * lineHeight - scrollTop}px`;
  band.style.height = `${(lockedHighlightRange.end - lockedHighlightRange.start + 1) * lineHeight}px`;
}

function highlightLockedFunction(funcName) {
  lockedHighlightRange = findFunctionLineRange($('source-code-locked').value, funcName);
  if (!lockedHighlightRange) {
    $('func-highlight-locked').innerHTML = '';
    return;
  }
  const { lineHeight, paddingTop } = getLockedCodeMetrics();
  const ta = $('source-code-locked');
  const targetTop = paddingTop + lockedHighlightRange.start * lineHeight;
  setLockedScrollTop(Math.max(0, targetTop - ta.clientHeight / 3));
  repositionLockedHighlightBand();
  renderLockedFuncSlots();
  if (codeTab === 'locked') playCoverSlip('is-landing');
}

const PROVIDER_CREDS_KEY = 'mynsn_provider_creds';
const LLM_PROVIDER_LABELS = { openai: 'OpenAI', anthropic: 'Anthropic', groq: 'Groq', ollama: 'Ollama（本機）' };
const LLM_DEFAULT_MODELS = {
  openai: 'gpt-4.1-mini',
  anthropic: 'claude-3-5-haiku-20241022',
  groq: 'llama-3.3-70b-versatile',
  ollama: 'llama3',
};
const LLM_PROVIDER_ORDER = ['openai', 'anthropic', 'groq', 'ollama'];
const ENGINE_SUPPORTED_PROVIDERS = ['openai', 'anthropic', 'groq', 'ollama'];

function loadProviderCreds() {
  const defaults = {
    openai: { api_key: '' },
    anthropic: { api_key: '' },
    groq: { api_key: '' },
    ollama: { base_url: 'http://localhost:11434' },
  };
  try {
    const raw = localStorage.getItem(PROVIDER_CREDS_KEY);
    if (raw) return Object.assign(defaults, JSON.parse(raw));
  } catch (err) {  }
  return defaults;
}

let providerCreds = loadProviderCreds();

function saveProviderCreds() {
  try { localStorage.setItem(PROVIDER_CREDS_KEY, JSON.stringify(providerCreds)); } catch (err) {  }
}

function isProviderConfigured(provider) {
  if (provider === 'ollama') return !!(providerCreds.ollama.base_url || '').trim();
  return !!(providerCreds[provider].api_key || '').trim();
}

function availableProviders() {
  return LLM_PROVIDER_ORDER.filter(isProviderConfigured);
}

function buildLlmPayload(provider, model) {
  return {
    provider,
    model,
    base_url: providerCreds.ollama.base_url || '',
    api_key: provider === 'ollama' ? '' : (providerCreds[provider].api_key || ''),
  };
}

const ACTIVE_LLM_KEY = 'mynsn_active_llm';

function loadActiveLlm() {
  try {
    const raw = localStorage.getItem(ACTIVE_LLM_KEY);
    if (raw) return JSON.parse(raw);
  } catch (err) {  }
  return { provider: '', model: '' };
}

let activeLlm = loadActiveLlm();

function saveActiveLlm() {
  try { localStorage.setItem(ACTIVE_LLM_KEY, JSON.stringify(activeLlm)); } catch (err) {  }
}

function getActiveLlm() {
  const providers = availableProviders();
  if (!providers.length) return null;
  const provider = providers.includes(activeLlm.provider) ? activeLlm.provider : providers[0];
  const model = (provider === activeLlm.provider && activeLlm.model)
    ? activeLlm.model
    : (LLM_DEFAULT_MODELS[provider] || '');
  return { provider, model };
}

function formIsProviderConfigured(provider) {
  if (provider === 'ollama') return !!$('settings-ollama-url').value.trim();
  const fieldId = { openai: 'settings-openai-key', anthropic: 'settings-anthropic-key', groq: 'settings-groq-key' }[provider];
  return !!$(fieldId).value.trim();
}

function populateActiveLlmPicker() {
  const providers = LLM_PROVIDER_ORDER.filter(formIsProviderConfigured);
  const sel = $('active-llm-provider');
  const prevValue = sel.value;
  sel.innerHTML = '';
  providers.forEach((p) => {
    const opt = document.createElement('option');
    opt.value = p;
    opt.textContent = LLM_PROVIDER_LABELS[p];
    sel.appendChild(opt);
  });
  const hasAny = providers.length > 0;
  $('active-llm-none').classList.toggle('hidden', hasAny);
  $('active-llm-fields').classList.toggle('hidden', !hasAny);
  if (!hasAny) return;
  if (providers.includes(prevValue)) {
    sel.value = prevValue;
  } else if (providers.includes(activeLlm.provider)) {
    sel.value = activeLlm.provider;
    $('active-llm-model').value = activeLlm.model || LLM_DEFAULT_MODELS[activeLlm.provider] || '';
    return;
  }
  if (!$('active-llm-model').value.trim()) {
    $('active-llm-model').value = LLM_DEFAULT_MODELS[sel.value] || '';
  }
}
function commitActiveLlm() {
  if ($('active-llm-fields').classList.contains('hidden')) return;
  activeLlm = {
    provider: $('active-llm-provider').value,
    model: $('active-llm-model').value.trim(),
  };
  saveActiveLlm();
  refreshLlmDisplays();
}
$('active-llm-provider').onchange = () => {
  $('active-llm-model').value = LLM_DEFAULT_MODELS[$('active-llm-provider').value] || '';
  commitActiveLlm();
};
$('active-llm-model').addEventListener('input', commitActiveLlm);
['settings-openai-key', 'settings-anthropic-key', 'settings-groq-key', 'settings-ollama-url'].forEach((id) => {
  $(id).addEventListener('input', populateActiveLlmPicker);
});

// AI 生成區自己的廠商／模型選擇；使用者沒改過就跟著設定頁的「使用中」走，改了只影響 AI 生成
let aiGenLlm = null;
function populateAiPicker(active) {
  const providers = availableProviders();
  const sel = $('ai-provider');
  sel.innerHTML = '';
  providers.forEach((p) => {
    const opt = document.createElement('option');
    opt.value = p;
    opt.textContent = LLM_PROVIDER_LABELS[p];
    sel.appendChild(opt);
  });
  if (!active) return;
  if (!aiGenLlm || !providers.includes(aiGenLlm.provider)) aiGenLlm = null;
  const current = aiGenLlm || active;
  sel.value = current.provider;
  if (document.activeElement !== $('ai-model')) $('ai-model').value = current.model;
}
$('ai-provider').onchange = () => {
  const provider = $('ai-provider').value;
  aiGenLlm = { provider, model:LLM_DEFAULT_MODELS[provider] || '' };
  $('ai-model').value = aiGenLlm.model;
};
$('ai-model').addEventListener('input', () => {
  aiGenLlm = { provider:$('ai-provider').value, model:$('ai-model').value.trim() };
});

function refreshLlmDisplays() {
  const active = getActiveLlm();
  $('ai-no-provider').classList.toggle('hidden', !!active);
  $('ai-picker').classList.toggle('hidden', !active);
  populateAiPicker(active);

  const supported = !!active && ENGINE_SUPPORTED_PROVIDERS.includes(active.provider);
  $('llm-engine-warning').classList.toggle('hidden', !active || supported);
  $('btn-generate').disabled = !active || !supported;
}

function fillSettingsForm() {
  $('settings-openai-key').value = providerCreds.openai.api_key || '';
  $('settings-anthropic-key').value = providerCreds.anthropic.api_key || '';
  $('settings-groq-key').value = providerCreds.groq.api_key || '';
  $('settings-ollama-url').value = providerCreds.ollama.base_url || '';
  populateActiveLlmPicker();
}

let terminalSettingsActionHint = null;
let terminalSettingsStatusTimer = 0;
let terminalSettingsStyleResetTimer = 0;
let terminalSettingsStatusLocked = false;

function renderTerminalSettingsHint(message) {
  if (!terminalSettingsActionHint) return;
  const characters = [...message];
  terminalSettingsActionHint.dataset.message = message;
  terminalSettingsActionHint.replaceChildren(...characters.map((character) => {
    const span = document.createElement('span');
    span.textContent = character;
    return span;
  }));
  requestAnimationFrame(() => {
    if (terminalSettingsActionHint.dataset.message !== message) return;
    const characterCount = Math.max(1, characters.length);
    const characterSlotHeight = terminalSettingsActionHint.clientHeight / characterCount;
    const fittedSize = Math.min(
      characterSlotHeight * .72,
      terminalSettingsActionHint.clientWidth * .72
    );
    terminalSettingsActionHint.style.setProperty('--terminal-hint-font-size', `${fittedSize}px`);
  });
}

function showTerminalSettingsStatus(message, duration = 2000) {
  if (!terminalSettingsActionHint) return;
  clearTimeout(terminalSettingsStatusTimer);
  clearTimeout(terminalSettingsStyleResetTimer);
  terminalSettingsStatusLocked = true;
  renderTerminalSettingsHint(message);
  terminalSettingsActionHint.classList.add('is-visible', 'is-status');
  terminalSettingsStatusTimer = setTimeout(() => {
    terminalSettingsActionHint.classList.remove('is-visible');
    terminalSettingsStyleResetTimer = setTimeout(() => {
      terminalSettingsActionHint.classList.remove('is-status');
      terminalSettingsStatusLocked = false;
    }, 180);
  }, duration);
}

$('btn-settings-save').onclick = () => {
  providerCreds = {
    openai: { api_key: $('settings-openai-key').value.trim() },
    anthropic: { api_key: $('settings-anthropic-key').value.trim() },
    groq: { api_key: $('settings-groq-key').value.trim() },
    ollama: { base_url: $('settings-ollama-url').value.trim() },
  };
  saveProviderCreds();
  populateActiveLlmPicker();
  refreshLlmDisplays();
  showTerminalSettingsStatus('已儲存設定');
};

async function testConnection(provider, apiKey, baseUrl, resultElId, btnEl) {
  const resultEl = $(resultElId);
  resultEl.className = 'terminal-provider-result is-testing';
  resultEl.textContent = '測試中…';
  btnEl.disabled = true;
  try {
    const resp = await fetch(appUrl('/api/test-llm-connection'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ provider, api_key: apiKey, base_url: baseUrl }),
    });
    const data = await resp.json();
    resultEl.textContent = data.message;
    resultEl.className = `terminal-provider-result ${data.ok ? 'is-success' : 'is-error'}`;
  } catch (err) {
    resultEl.textContent = `測試失敗：${err.message}`;
    resultEl.className = 'terminal-provider-result is-error';
  } finally {
    btnEl.disabled = false;
  }
}

$('btn-test-openai').onclick = () =>
  testConnection('openai', $('settings-openai-key').value.trim(), '', 'test-openai-result', $('btn-test-openai'));
$('btn-test-anthropic').onclick = () =>
  testConnection('anthropic', $('settings-anthropic-key').value.trim(), '', 'test-anthropic-result', $('btn-test-anthropic'));
$('btn-test-groq').onclick = () =>
  testConnection('groq', $('settings-groq-key').value.trim(), '', 'test-groq-result', $('btn-test-groq'));
$('btn-test-ollama').onclick = () =>
  testConnection('ollama', '', $('settings-ollama-url').value.trim(), 'test-ollama-result', $('btn-test-ollama'));

function initTerminalSettingsUI() {
  const page = $('page-settings');
  const panel = page.querySelector('.history-panel');
  const providers = [
    {
      id:'anthropic', name:'ANTHROPIC', field:'settings-anthropic-key', result:'test-anthropic-result', label:'API KEY / SK-ANT-...', color:'#D97757', rgb:'217,119,87',
      logo:'assets/claude-duotone-rounded-512.webp',
    },
    {
      id:'openai', name:'OPENAI', field:'settings-openai-key', result:'test-openai-result', label:'API KEY / SK-...', color:'#10A7E8', rgb:'16,167,232',
      logo:'assets/openai-icon.png',
    },
    {
      id:'groq', name:'GROQ', field:'settings-groq-key', result:'test-groq-result', label:'API KEY / GSK_...', color:'#F55036', rgb:'245,80,54',
      logo:'assets/groq-black-icon-logo-png_seeklogo-611636.png',
    },
    {
      id:'ollama', name:'OLLAMA', field:'settings-ollama-url', result:'test-ollama-result', label:'LOCAL ENDPOINT / URL', color:'#F5F3EE', rgb:'245,243,238',
      logo:'assets/ollama-dark.webp',
    },
  ];
  const originalChildren = [...panel.children];
  const fields = Object.fromEntries(providers.map((provider) => [provider.id, $(provider.field)]));
  const results = Object.fromEntries(providers.map((provider) => [provider.id, $(provider.result)]));
  const saveButton = $('btn-settings-save');
  originalChildren.forEach((element) => element.classList.add('hidden'));

  const shell = panel;
  shell.classList.add('terminal-settings-shell');
  const nav = document.createElement('nav');
  nav.className = 'terminal-provider-nav';
  nav.setAttribute('aria-label', 'API provider');
  const main = document.createElement('div');
  main.className = 'terminal-settings-main';
  const testButton = document.createElement('button');
  testButton.type = 'button';
  testButton.className = 'terminal-settings-test';
  testButton.setAttribute('aria-label', '測試目前連線');
  testButton.dataset.hint = '測試連線';
  testButton.title = 'TEST CONNECTION';
  testButton.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M8 3h8M10 3v5l-5 9a2 2 0 0 0 1.8 3h10.4A2 2 0 0 0 19 17l-5-9V3"/><path d="M8 15h8"/><circle cx="11" cy="13" r="1"/></svg>';
  const saveRow = document.createElement('div');
  saveRow.className = 'terminal-settings-save-row';
  saveButton.className = 'terminal-settings-save';
  saveButton.setAttribute('aria-label', '儲存設定');
  saveButton.dataset.hint = '儲存設定';
  saveButton.title = 'SAVE CONFIG';
  saveButton.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M5 3h12l2 2v16H5z"/><path d="M8 3v6h8V3M8 21v-7h8v7"/></svg>';
  saveRow.append(saveButton);
  const actionHint = document.createElement('div');
  actionHint.className = 'terminal-settings-action-hint';
  terminalSettingsActionHint = actionHint;
  const bindActionHint = (button, text) => {
    const showHint = () => {
      if (terminalSettingsStatusLocked) return;
      actionHint.classList.remove('is-status');
      renderTerminalSettingsHint(text);
      actionHint.classList.add('is-visible');
    };
    const hideHint = () => {
      if (!terminalSettingsStatusLocked) actionHint.classList.remove('is-visible');
    };
    button.addEventListener('pointerenter', showHint);
    button.addEventListener('pointerleave', hideHint);
    button.addEventListener('focus', showHint);
    button.addEventListener('blur', hideHint);
  };
  bindActionHint(saveButton, '儲存設定');
  bindActionHint(testButton, '測試連線');

  let activeProvider = providers[0];
  const activate = (provider) => {
    activeProvider = provider;
    shell.style.setProperty('--terminal-color', provider.color);
    shell.style.setProperty('--terminal-rgb', provider.rgb);
    nav.querySelectorAll('.terminal-provider-tab').forEach((tab) => tab.classList.toggle('is-active', tab.dataset.provider === provider.id));
    main.querySelectorAll('.terminal-provider-panel').forEach((providerPanel) => providerPanel.classList.toggle('is-active', providerPanel.dataset.provider === provider.id));
  };

  providers.forEach((provider, index) => {
    const tab = document.createElement('button');
    tab.type = 'button';
    tab.className = 'terminal-provider-tab';
    tab.dataset.provider = provider.id;
    tab.textContent = provider.name;
    tab.onclick = () => activate(provider);
    nav.append(tab);

    const providerPanel = document.createElement('section');
    providerPanel.className = 'terminal-provider-panel';
    providerPanel.dataset.provider = provider.id;
    const icon = document.createElement('div');
    icon.className = 'terminal-provider-icon';
    icon.style.setProperty('--provider-logo', `url("${provider.logo}")`);
    const name = document.createElement('div');
    name.className = 'terminal-provider-name';
    name.textContent = provider.name;
    const label = document.createElement('label');
    label.className = 'terminal-provider-input-label';
    label.htmlFor = provider.field;
    label.textContent = provider.label;
    const inputLine = document.createElement('div');
    inputLine.className = 'terminal-provider-input-line';
    inputLine.append(fields[provider.id]);
    results[provider.id].classList.add('terminal-provider-result');
    providerPanel.append(icon, name, label, inputLine, results[provider.id]);
    main.append(providerPanel);
    if (index === 0) activate(provider);
  });

  testButton.onclick = () => {
    const isOllama = activeProvider.id === 'ollama';
    testConnection(
      activeProvider.id,
      isOllama ? '' : fields[activeProvider.id].value.trim(),
      isOllama ? fields[activeProvider.id].value.trim() : '',
      activeProvider.result,
      testButton,
    );
  };
  shell.append(nav, main, testButton, saveRow, actionHint);
  activate(providers[0]);
}

initTerminalSettingsUI();

fillSettingsForm();
refreshLlmDisplays();

function switchPage(name) {
  document.querySelectorAll('.page').forEach((el) => el.classList.remove('active'));
  $('page-' + name).classList.add('active');
  $('app-content').classList.toggle('landing-active', name === 'test' && !$('test-entry-screen').classList.contains('hidden'));
  if (name === 'library') loadLibrary();
}

function goToTestHome() {
  switchPage('test');
  resetAll();
}

function renderStepper() {
  document.querySelectorAll('.step-dot').forEach((el) => {
    el.classList.toggle('active', Number(el.dataset.step) === currentStep);
  });
  document.querySelectorAll('.step-panel-body').forEach((el) => {
    el.classList.toggle('active', Number(el.dataset.step) === currentStep);
  });
  $('shared-replay-controls').classList.toggle('hidden', currentStep !== 4 && currentStep !== 4.5);
  // 生成進行中：隱藏「選擇」虛線框與「移除選擇」，避免中途換掉測試對象
  $('code-pane-locked').classList.toggle('is-running', currentStep === 4 || currentStep === 4.5);
}

function goToStep(n) {
  currentStep = n;
  if (n === 1) {
    switchCodeTab('edit');
    setTestScreenFocus('code');
  } else if (n === 5) {
    setTestScreenFocus('report');
  } else {
    setTestScreenFocus('control');
  }
  renderStepper();
}

const EXECUTION_STEPS = new Set([4, 4.5, 5]);

function maybeGoToStep(n) {
  if (vizReplay.mode === 'replay' && !vizReplay.playing
      && EXECUTION_STEPS.has(currentStep) && EXECUTION_STEPS.has(n)) {
    goToStep(n);
    return;
  }
  if (n < currentStep || (currentStep === 4 && n === 4.5)) goToStep(n);
}

renderStepper();

function importShowError(msg) {
  $('import-error').textContent = msg;
  $('import-error').classList.toggle('hidden', !msg);
}

let sourceProvider = 'github';

// load:false 給之後會自己呼叫 ghLoadRepos 的地方，避免兩次載入互相覆蓋選取
function setImportMode(mode, { load = true } = {}) {
  const isRepo = mode === 'github' || mode === 'gitlab';
  ['upload', 'github', 'gitlab', 'ai'].forEach((m) => $(`btn-mode-${m}`).classList.toggle('active', mode === m));
  placeImportSourceLink();
  $('import-upload-panel').classList.toggle('hidden', mode !== 'upload');
  $('import-github-panel').classList.toggle('hidden', !isRepo);
  $('import-ai-panel').classList.toggle('hidden', mode !== 'ai');
  importShowError('');
  if (!isRepo) return;

  sourceProvider = mode;
  refreshSourceIdentityOptions();
  const connected = $('scm-identity').options.length > 0;
  $('gh-not-connected').textContent = `尚未連接 ${mode === 'gitlab' ? 'GitLab' : 'GitHub'}，請先登入並新增平台帳號。`;
  $('gh-not-connected').classList.toggle('hidden', connected);
  $('gh-browse').classList.toggle('hidden', !connected);
  $('gh-repo').innerHTML = '<option value="">── 選擇 repo ──</option>';
  $('gh-branch').innerHTML = '<option value="">── 先選 repo ──</option>';
  $('gh-branch').disabled = true;
  $('gh-file').innerHTML = '<option value="">── 先選分支 ──</option>';
  $('gh-file').disabled = true;
  if (connected && load) ghLoadRepos();
}
['upload', 'github', 'gitlab', 'ai'].forEach((m) => { $(`btn-mode-${m}`).onclick = () => setImportMode(m); });
// 被選取的來源圖示與中間玻片之間的水平方塊虛線
function placeImportSourceLink() {
  const line = $('import-source-link');
  const stage = $('import-popover');
  const btn = stage.querySelector('.import-source.active');
  const icon = btn?.firstElementChild;
  if (!btn || !icon || getComputedStyle(stage.querySelector('.import-sources')).position !== 'absolute') { line.hidden = true; return; }
  const st = stage.getBoundingClientRect();
  const b = btn.getBoundingClientRect();
  const slide = $('import-slide').getBoundingClientRect();
  // 用未縮放的尺寸計算，避免 hover 放大時位置偏移
  const cx = b.left + b.width / 2;
  const top = b.top + b.height / 2 - btn.offsetHeight / 2;
  const iconSize = parseFloat(getComputedStyle(icon).height);
  const padTop = parseFloat(getComputedStyle(btn).paddingTop);
  const gap = parseFloat(getComputedStyle(document.documentElement).fontSize) * 0.6;
  const x0 = cx + iconSize / 2 + gap;
  const x1 = slide.left - gap;
  line.hidden = x1 <= x0;
  line.style.left = `${x0 - st.left}px`;
  line.style.width = `${Math.max(0, x1 - x0)}px`;
  line.style.top = `${top + padTop + iconSize / 2 - st.top}px`;
}
window.addEventListener('resize', placeImportSourceLink);

async function loadUploadedFile(file) {
  if (!file) return;
  importShowError('');
  if (!/\.py$/i.test(file.name)) { importShowError('請選擇 .py 檔案'); return; }
  try {
    const text = await file.text();
    setPendingImport(text, file.name);
  } catch (err) {
    importShowError(`讀取檔案失敗：${err.message}`);
  }
}
$('source-file').onchange = () => {
  const file = $('source-file').files[0];
  $('source-file').value = '';
  loadUploadedFile(file);
};
// 拖曳上傳
const uploadDrop = $('upload-drop');
['dragenter', 'dragover'].forEach((type) => uploadDrop.addEventListener(type, (e) => {
  e.preventDefault();
  uploadDrop.classList.add('is-dragover');
}));
['dragleave', 'drop'].forEach((type) => uploadDrop.addEventListener(type, () => uploadDrop.classList.remove('is-dragover')));
uploadDrop.addEventListener('drop', (e) => {
  e.preventDefault();
  loadUploadedFile(e.dataTransfer?.files?.[0]);
});

$('btn-ai-generate').onclick = async () => {
  const description = $('ai-description').value.trim();
  importShowError('');
  if (!description) { importShowError('請輸入描述'); return; }
  if (!getActiveLlm()) {
    importShowError('尚未設定任何 AI 供應商，請先到左側「設定」頁面設定');
    return;
  }
  const provider = $('ai-provider').value;
  const model = $('ai-model').value.trim();
  if (!model) { importShowError('請輸入模型名稱'); return; }

  $('btn-ai-generate').disabled = true;
  $('btn-ai-generate').textContent = '生成中…';
  try {
    const resp = await fetch(appUrl('/api/generate-code'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ description, llm: buildLlmPayload(provider, model) }),
    });
    const data = await resp.json();
    if (!resp.ok) throw new Error(data.detail || 'AI 生成失敗');
    setPendingImport(data.source_code, 'AI 生成');
  } catch (err) {
    importShowError(err.message);
  } finally {
    $('btn-ai-generate').disabled = false;
    $('btn-ai-generate').textContent = '生成程式碼';
  }
};

let currentAccount = null;
let csrfToken = '';
let ghRepoMap = {};
let ghOAuthPopup = null;
let ghPopupWatcher = null;
let oauthActionMode = 'login';
let selectedAccountIdentityId = '';
let accountRepositoryLoadSequence = 0;
let accountRepositoryObserver = null;
let accountRepositoryState = null;
let pendingAccountRepository = null;
const ACCOUNT_REPOSITORY_CACHE_PREFIX = 'mynsn:account-repositories:';

function readAccountRepositoryCache(identityId) {
  try {
    const value = sessionStorage.getItem(`${ACCOUNT_REPOSITORY_CACHE_PREFIX}${identityId}`);
    return value ? JSON.parse(value) : null;
  } catch {
    return null;
  }
}

function writeAccountRepositoryCache(state) {
  try {
    sessionStorage.setItem(`${ACCOUNT_REPOSITORY_CACHE_PREFIX}${state.identity.id}`, JSON.stringify({
      page:state.page,
      hasMore:state.hasMore,
      total:state.total,
      items:state.items,
    }));
  } catch {
    return;
  }
}

function removeAccountRepositoryCache(identityId) {
  try {
    sessionStorage.removeItem(`${ACCOUNT_REPOSITORY_CACHE_PREFIX}${identityId}`);
  } catch {
    return;
  }
}

function applyProviderIcon(element, provider) {
  const isGitLab = provider === 'gitlab';
  element.classList.toggle('gitlab-provider-icon', isGitLab);
  element.classList.toggle('github-provider-icon', !isGitLab);
  element.title = isGitLab ? 'GitLab' : 'GitHub';
}

function ghShowDeviceError(msg) {
  $('gh-device-error').textContent = msg;
  $('gh-device-error').classList.toggle('hidden', !msg);
}

async function ghFetch(path) {
  const resp = await fetch(appUrl(path));
  const data = await resp.json();
  if (!resp.ok) {
    const error = new Error(typeof data.detail === 'string' ? data.detail : JSON.stringify(data.detail));
    error.status = resp.status;
    throw error;
  }
  return data;
}

function csrfHeaders(headers = {}) {
  return { ...headers, 'X-CSRF-Token': csrfToken };
}

async function restoreAuthSession() {
  const resp = await fetch(appUrl('/api/auth/session'));
  const data = await resp.json();
  currentAccount = data.authenticated ? data.account : null;
  csrfToken = data.authenticated ? data.csrf_token : '';
  updateAccountUI();
  refreshSourceIdentityOptions();
  if (currentAccount?.providers?.length) {
    hide('gh-not-connected');
    show('gh-browse');
  } else {
    show('gh-not-connected');
    hide('gh-browse');
  }
  return Boolean(currentAccount);
}

let accountViewFlag = 'default';
let accountCameraClockTimer = 0;
let accountRepositorySizingFrame = 0;
let accountRecentRunTimer = 0;
let accountRecentRunLoading = false;

function syncAccountRepositoryHeight() {
  const repositories = document.querySelector('.account-repositories');
  const content = $('app-content');
  const recentRun = $('account-recent-run');
  if (!repositories || !content || !recentRun || accountViewFlag !== 'account') return;
  const contentRect = content.getBoundingClientRect();
  const jobsGap = Math.max(8, innerHeight * .012);
  recentRun.style.left = `${contentRect.left}px`;
  recentRun.style.top = `${contentRect.bottom + jobsGap}px`;
  recentRun.style.width = `${contentRect.width}px`;
  recentRun.style.maxHeight = `${Math.max(0, innerHeight - contentRect.bottom - jobsGap)}px`;
  if ($('account-menu').classList.contains('hidden')) return;
  const repositoryRect = repositories.getBoundingClientRect();
  repositories.style.height = `${Math.max(0, contentRect.bottom - repositoryRect.top)}px`;
}

function animateAccountRepositoryHeight() {
  cancelAnimationFrame(accountRepositorySizingFrame);
  const startedAt = performance.now();
  const update = (now) => {
    syncAccountRepositoryHeight();
    if (now - startedAt < 650 && accountViewFlag === 'account') {
      accountRepositorySizingFrame = requestAnimationFrame(update);
    }
  };
  accountRepositorySizingFrame = requestAnimationFrame(update);
}

window.addEventListener('resize', syncAccountRepositoryHeight);

function updateAccountCameraClock() {
  const clock = $('account-camera-time');
  if (!clock) return;
  const now = new Date();
  const date = now.toLocaleDateString('zh-TW', {
    year:'numeric', month:'2-digit', day:'2-digit',
  });
  const time = now.toLocaleTimeString('zh-TW', {
    hour12:false, hour:'2-digit', minute:'2-digit', second:'2-digit',
  });
  clock.dateTime = now.toISOString();
  clock.textContent = `${date}  ${time}`;
}

function renderAccountRecentRun(environment) {
  const panel = $('account-recent-run');
  const card = $('account-recent-run-card');
  card.innerHTML = '';
  card.removeAttribute('role');
  card.removeAttribute('tabindex');
  card.onclick = null;
  card.onkeydown = null;
  panel.classList.toggle('has-recent-run', Boolean(environment));
  if (!environment) return;
  const run = environment.latest_run;
  const statusLabels = {
    queued:'排隊中', running:'執行中', succeeded:'已完成', failed:'失敗', cancelled:'已取消',
  };
  const status = statusLabels[run.status] || run.status;
  const main = document.createElement('div');
  main.className = 'account-recent-run-main';
  const name = document.createElement('strong');
  name.textContent = environment.name;
  const coverageValue = run.coverage_pct;
  const coverage = document.createElement('span');
  coverage.className = 'account-recent-run-coverage';
  if (coverageValue == null) {
    coverage.textContent = '—';
  } else {
    coverage.textContent = `${coverageValue}%`;
    coverage.classList.add(
      coverageValue >= 80 ? 'coverage-high' : coverageValue >= 50 ? 'coverage-mid' : 'coverage-low'
    );
  }
  main.append(name, coverage);
  const detail = document.createElement('small');
  detail.textContent = status;
  card.append(main, detail);
  card.setAttribute('role', 'link');
  card.tabIndex = 0;
  const openRecentEnvironment = (event) => {
    event.stopPropagation();
    closeAllAccountPanels();
    openEnvironment(environment.id);
  };
  card.onclick = openRecentEnvironment;
  card.onkeydown = (event) => {
    if (event.key === 'Enter' || event.key === ' ') openRecentEnvironment(event);
  };
}

async function loadAccountRecentRun() {
  if (!currentAccount || accountViewFlag !== 'account' || accountRecentRunLoading) return;
  accountRecentRunLoading = true;
  try {
    const response = await fetch(appUrl('/api/environments'));
    const environments = await response.json();
    if (!response.ok) throw new Error(environments.detail || '無法讀取最近執行環境');
    const latest = environments
      .filter((environment) => environment.latest_run)
      .sort((left, right) => {
        const leftTime = left.latest_run.created_at || left.updated_at || '';
        const rightTime = right.latest_run.created_at || right.updated_at || '';
        return rightTime.localeCompare(leftTime);
      })[0] || null;
    renderAccountRecentRun(latest);
    syncAccountRepositoryHeight();
  } catch {
    renderAccountRecentRun(null);
  } finally {
    accountRecentRunLoading = false;
  }
}

function setAccountViewFlag(nextFlag) {
  accountViewFlag = nextFlag === 'account' ? 'account' : 'default';
  document.querySelector('.app')?.classList.toggle('account-view-open', accountViewFlag === 'account');
  clearInterval(accountCameraClockTimer);
  clearInterval(accountRecentRunTimer);
  accountCameraClockTimer = 0;
  accountRecentRunTimer = 0;
  if (accountViewFlag === 'account') {
    updateAccountCameraClock();
    accountCameraClockTimer = setInterval(updateAccountCameraClock, 1000);
    loadAccountRecentRun();
    accountRecentRunTimer = setInterval(loadAccountRecentRun, 5000);
    animateAccountRepositoryHeight();
  } else {
    cancelAnimationFrame(accountRepositorySizingFrame);
    document.querySelector('.account-repositories')?.style.removeProperty('height');
    $('account-recent-run').classList.remove('has-recent-run');
  }
}

function closeAllAccountPanels() {
  hide('provider-popup');
  hide('gh-connecting-panel');
  hide('account-menu');
  hide('account-linked-identities');
  accountRepositoryObserver?.disconnect();
  accountRepositoryObserver = null;
  setAccountViewFlag('default');
}

$('btn-account').onclick = () => {
  const panelId = currentAccount ? 'account-menu' : 'provider-popup';
  const willShow = $(panelId).classList.contains('hidden');
  closeAllAccountPanels();
  if (willShow) {
    oauthActionMode = currentAccount ? 'link' : 'login';
    $('oauth-provider-title').textContent = currentAccount ? '新增平台帳號' : '選擇要登入的平台';
    show(panelId);
    setAccountViewFlag('account');
    if (currentAccount) loadAccountRepositories();
  }
};

document.addEventListener('click', (e) => {
  if (e.target.closest('.account-wrap, .account-workspace')) return;
  if (ghOAuthPopup && !ghOAuthPopup.closed) return;
  closeAllAccountPanels();
});

function updateAccountUI() {
  const accountButton = $('btn-account');
  const linkedIdentities = $('account-linked-identities');
  linkedIdentities.innerHTML = '';
  if (currentAccount) {
    const identities = currentAccount.providers || [];
    const addIdentity = document.createElement('button');
    addIdentity.type = 'button';
    addIdentity.className = 'account-linked-add';
    addIdentity.innerHTML = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 5v14M5 12h14" /></svg><span>新增帳號</span>';
    addIdentity.onclick = (event) => {
      event.stopPropagation();
      openAddAccountPanel();
    };
    linkedIdentities.append(addIdentity);
    if (!identities.some((identity) => identity.id === selectedAccountIdentityId)) {
      selectedAccountIdentityId = identities[0]?.id || '';
    }
    const providerIdentity = identities.find((identity) => identity.id === selectedAccountIdentityId)
      || identities[0]
      || null;
    const isPrimaryIdentity = providerIdentity?.id === identities[0]?.id;
    const accountName = isPrimaryIdentity
      ? currentAccount.display_name || providerIdentity?.provider_login || '帳號'
      : providerIdentity?.provider_login || '帳號';
    const providerId = providerIdentity?.provider_login || currentAccount.id || '—';
    $('account-avatar').style.backgroundImage = currentAccount.avatar_url
      ? `url(${currentAccount.avatar_url})`
      : '';
    const displayedAvatar = providerIdentity?.avatar_url || currentAccount.avatar_url;
    $('account-workspace-avatar').style.backgroundImage = displayedAvatar
      ? `url(${displayedAvatar})`
      : '';
    $('account-workspace-name').textContent = accountName;
    $('account-workspace-id').textContent = providerId;
    applyProviderIcon($('account-workspace-provider'), providerIdentity?.provider);
    $('account-identity-count').textContent = String(identities.length);
    identities.forEach((identity) => {
      const login = identity.provider_login || identity.provider_user_id;
      const row = document.createElement('div');
      row.tabIndex = 0;
      row.setAttribute('role', 'button');
      row.className = 'account-linked-identity';
      row.classList.toggle('is-active', identity.id === selectedAccountIdentityId);
      const avatar = document.createElement('span');
      avatar.className = 'account-profile-avatar';
      const avatarUrl = identity.avatar_url || currentAccount.avatar_url;
      if (avatarUrl) avatar.style.backgroundImage = `url(${avatarUrl})`;
      const copy = document.createElement('div');
      copy.className = 'account-profile-copy';
      const name = document.createElement('strong');
      name.textContent = login;
      const detail = document.createElement('small');
      detail.append(document.createTextNode(`@${login} · `));
      const providerIcon = document.createElement('span');
      providerIcon.className = 'account-provider-icon';
      applyProviderIcon(providerIcon, identity.provider);
      detail.append(providerIcon);
      copy.append(name, detail);
      const unlink = document.createElement('button');
      unlink.type = 'button';
      unlink.className = 'account-identity-unlink';
      unlink.title = '解除綁定';
      unlink.setAttribute('aria-label', `解除綁定 ${login}`);
      unlink.innerHTML = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M9.5 14.5l5-5M8.8 8.8l-3 3a3.4 3.4 0 0 0 4.8 4.8l3-3M15.2 15.2l3-3a3.4 3.4 0 0 0-4.8-4.8l-3 3M4 4l16 16" /></svg>';
      unlink.onclick = async (event) => {
        event.stopPropagation();
        if (!confirm(`解除 @${login} 的連結？`)) return;
        const response = await fetch(appUrl(`/api/auth/identities/${encodeURIComponent(identity.id)}`), {
          method:'DELETE', headers:csrfHeaders(),
        });
        if (!response.ok) {
          const data = await response.json().catch(() => ({}));
          alert(data.detail || '無法解除帳號連結');
          return;
        }
        removeAccountRepositoryCache(identity.id);
        if (selectedAccountIdentityId === identity.id) selectedAccountIdentityId = '';
        await restoreAuthSession();
        show('account-menu');
        setAccountViewFlag('account');
        loadAccountRepositories();
      };
      row.append(avatar, copy, unlink);
      const selectIdentity = (event) => {
        event.stopPropagation();
        selectedAccountIdentityId = identity.id;
        hide('account-linked-identities');
        updateAccountUI();
        refreshSourceIdentityOptions();
        $('scm-identity').value = identity.id;
        loadAccountRepositories();
      };
      row.onclick = selectIdentity;
      row.onkeydown = (event) => {
        if (event.key === 'Enter' || event.key === ' ') selectIdentity(event);
      };
      linkedIdentities.append(row);
    });
    $('account-avatar').classList.add('avatar-connected');
    $('account-label').textContent = accountName;
    accountButton.classList.add('is-authenticated');
    accountButton.title = accountName;
    accountButton.setAttribute('aria-label', `${accountName} 的帳號選單`);
  } else {
    selectedAccountIdentityId = '';
    $('account-avatar').style.backgroundImage = '';
    $('account-workspace-avatar').style.backgroundImage = '';
    $('account-workspace-name').textContent = '帳號';
    $('account-workspace-id').textContent = '—';
    applyProviderIcon($('account-workspace-provider'), 'github');
    $('account-identity-count').textContent = '0';
    $('account-avatar').classList.remove('avatar-connected');
    $('account-label').textContent = '登入';
    accountButton.classList.remove('is-authenticated');
    accountButton.title = '';
    accountButton.setAttribute('aria-label', '登入');
  }
}

$('btn-switch-account-identity').onclick = () => {
  $('account-linked-identities').classList.toggle('hidden');
};

function refreshSourceIdentityOptions() {
  const select = $('scm-identity');
  if (!select) return;
  const previous = select.value;
  select.innerHTML = '';
  (currentAccount?.providers || []).filter((identity) => identity.provider === sourceProvider).forEach((identity) => {
    const option = document.createElement('option');
    option.value = identity.id;
    option.dataset.provider = identity.provider;
    option.textContent = `${identity.provider === 'gitlab' ? 'GitLab' : 'GitHub'} · @${identity.provider_login || identity.provider_user_id}`;
    select.appendChild(option);
  });
  if ([...select.options].some((option) => option.value === previous)) select.value = previous;
}

function openAddAccountPanel() {
  oauthActionMode = 'link';
  $('oauth-provider-title').textContent = '新增平台帳號';
  hide('account-linked-identities');
  hide('account-menu');
  show('provider-popup');
}

$('btn-classic-interface').onclick = () => {
  window.location.assign(appUrl('index_classic.html'));
};

let oauthProvider = 'github';

function startProviderOAuth(provider) {
  oauthProvider = provider;
  hide('provider-popup');
  show('gh-connecting-panel');
  ghShowDeviceError('');
  const providerName = provider === 'gitlab' ? 'GitLab' : 'GitHub';
  $('gh-device-status').textContent = `等待完成 ${providerName} 授權…`;

  const w = 520, h = 680;
  const left = window.screenX + (window.outerWidth - w) / 2;
  const top = window.screenY + (window.outerHeight - h) / 2;
  ghOAuthPopup = window.open(
    appUrl(`/api/${provider}/oauth/${oauthActionMode}`), `${provider}-oauth-${oauthActionMode}`,
    `width=${w},height=${h},left=${left},top=${top}`
  );

  if (!ghOAuthPopup) {
    $('gh-device-status').textContent = '';
    ghShowDeviceError('瀏覽器擋住了彈出視窗，請允許本頁面的彈出視窗後再試一次');
    return;
  }

  clearInterval(ghPopupWatcher);
  ghPopupWatcher = setInterval(() => {
    if (ghOAuthPopup && ghOAuthPopup.closed) {
      clearInterval(ghPopupWatcher);
      if (!currentAccount) {
        $('gh-device-status').textContent = '';
        ghShowDeviceError('登入視窗已關閉，尚未完成授權');
      }
    }
  }, 500);
}

$('btn-choose-github').onclick = () => startProviderOAuth('github');
$('btn-choose-gitlab').onclick = () => startProviderOAuth('gitlab');

window.addEventListener('message', async (e) => {
  if (e.origin !== window.location.origin) return;
  const msg = e.data || {};
  if (msg.type === 'oauth-success') {
    clearInterval(ghPopupWatcher);
    await restoreAuthSession();
    closeAllAccountPanels();
    setImportMode(oauthProvider, { load:false });
    await ghLoadRepos();
  } else if (msg.type === 'oauth-error') {
    clearInterval(ghPopupWatcher);
    $('gh-device-status').textContent = '';
    ghShowDeviceError(msg.error || '登入失敗');
  }
});

async function ghLoadRepos() {
  importShowError('');
  try {
    const identity = getSelectedSourceIdentity();
    if (!identity) throw new Error('請先連接 GitHub 或 GitLab 帳號');
    const base = identity.provider === 'gitlab' ? '/api/gitlab/projects' : '/api/github/repos';
    const repos = await ghFetch(`${base}?identity_id=${encodeURIComponent(identity.id)}`);
    ghRepoMap = {};
    const sel = $('gh-repo');
    sel.innerHTML = '<option value="">── 選擇 repo ──</option>';
    repos.forEach((r) => {
      ghRepoMap[r.full_name] = r;
      const opt = document.createElement('option');
      opt.value = r.full_name;
      opt.textContent = r.full_name + (r.private ? '（private）' : '');
      sel.appendChild(opt);
    });
  } catch (err) {
    importShowError(err.message);
  }
}

function getSelectedSourceIdentity() {
  const identityId = $('scm-identity')?.value;
  return currentAccount?.providers?.find((identity) => identity.id === identityId) || null;
}

async function loadAccountRepositories() {
  const list = $('account-repository-list');
  const status = $('account-repository-status');
  const count = $('account-repository-count');
  const sentinel = $('account-repository-sentinel');
  const identity = currentAccount?.providers?.find(
    (item) => item.id === selectedAccountIdentityId
  );
  const sequence = ++accountRepositoryLoadSequence;
  accountRepositoryObserver?.disconnect();
  accountRepositoryObserver = null;
  accountRepositoryState = null;
  list.innerHTML = '';
  sentinel.textContent = '';
  count.textContent = '0';
  if (!identity) {
    status.textContent = '';
    return;
  }
  accountRepositoryState = {
    sequence, identity, page:0, loading:false, hasMore:true, loaded:0, total:null, items:[],
  };
  const cached = readAccountRepositoryCache(identity.id);
  if (cached && Array.isArray(cached.items)) {
    accountRepositoryState.page = Number(cached.page) || 0;
    accountRepositoryState.hasMore = Boolean(cached.hasMore);
    accountRepositoryState.total = Number.isFinite(cached.total) ? cached.total : null;
    accountRepositoryState.items = cached.items;
    accountRepositoryState.loaded = cached.items.length;
    cached.items.forEach((repository) => appendAccountRepositoryCard(repository, identity));
    status.textContent = cached.items.length ? '' : '沒有可存取的 repository';
    count.textContent = accountRepositoryState.total
      ?? `${accountRepositoryState.loaded}${accountRepositoryState.hasMore ? '+' : ''}`;
    sentinel.textContent = '';
  } else {
    await loadNextAccountRepositoryPage();
  }
  if (sequence !== accountRepositoryLoadSequence || !accountRepositoryState?.hasMore) return;
  observeAccountRepositorySentinel();
}

function observeAccountRepositorySentinel() {
  accountRepositoryObserver?.disconnect();
  accountRepositoryObserver = new IntersectionObserver((entries) => {
    if (entries.some((entry) => entry.isIntersecting)) loadNextAccountRepositoryPage();
  }, {
    root:$('account-repository-scroll'),
    rootMargin:'0px 0px 7rem 0px',
  });
  accountRepositoryObserver.observe($('account-repository-sentinel'));
}

function appendAccountRepositoryCard(repository, identity) {
  const card = document.createElement('button');
  card.type = 'button';
  card.className = 'account-repository-card';
  const heading = document.createElement('span');
  heading.className = 'account-repository-card-name';
  const icon = document.createElement('span');
  icon.className = 'account-provider-icon';
  applyProviderIcon(icon, identity.provider);
  const name = document.createElement('strong');
  name.textContent = repository.full_name.split('/').pop();
  heading.append(icon, name);
  const meta = document.createElement('small');
  meta.textContent = `${repository.private ? 'private' : 'public'} · ${repository.default_branch || 'main'}`;
  card.append(heading, meta);
  card.onclick = (event) => {
    event.stopPropagation();
    pendingAccountRepository = { identityId:identity.id, repository };
    sourceProvider = identity.provider;
    refreshSourceIdentityOptions();
    $('scm-identity').value = identity.id;
    closeAllAccountPanels();
    $('btn-lab-test').click();
  };
  $('account-repository-list').append(card);
}

async function loadNextAccountRepositoryPage() {
  const state = accountRepositoryState;
  if (!state || state.loading || !state.hasMore) return;
  state.loading = true;
  const nextPage = state.page + 1;
  const status = $('account-repository-status');
  const sentinel = $('account-repository-sentinel');
  if (nextPage === 1) status.textContent = 'READING REPOSITORIES...';
  else sentinel.textContent = 'LOADING...';
  try {
    const base = state.identity.provider === 'gitlab'
      ? '/api/gitlab/projects-paged'
      : '/api/github/repos-paged';
    let result;
    try {
      result = await ghFetch(
        `${base}?identity_id=${encodeURIComponent(state.identity.id)}&page=${nextPage}&per_page=30`
      );
    } catch (error) {
      if (error.status !== 404) throw error;
      const fallbackBase = state.identity.provider === 'gitlab'
        ? '/api/gitlab/projects'
        : '/api/github/repos';
      const repositories = await ghFetch(
        `${fallbackBase}?identity_id=${encodeURIComponent(state.identity.id)}`
      );
      const start = (nextPage - 1) * 30;
      result = {
        items:repositories.slice(start, start + 30),
        page:nextPage,
        has_more:start + 30 < repositories.length,
        total:repositories.length,
      };
    }
    if (state.sequence !== accountRepositoryLoadSequence) return;
    result.items.forEach((repository) => appendAccountRepositoryCard(repository, state.identity));
    state.page = result.page;
    state.loaded += result.items.length;
    state.items.push(...result.items);
    state.hasMore = Boolean(result.has_more);
    state.total = Number.isFinite(result.total) ? result.total : null;
    status.textContent = state.loaded ? '' : '沒有可存取的 repository';
    $('account-repository-count').textContent = result.total ?? `${state.loaded}${state.hasMore ? '+' : ''}`;
    sentinel.textContent = '';
    writeAccountRepositoryCache(state);
    if (!state.hasMore) accountRepositoryObserver?.disconnect();
  } catch (error) {
    if (state.sequence === accountRepositoryLoadSequence) {
      if (nextPage === 1) status.textContent = error.message;
      else sentinel.textContent = `載入失敗：${error.message}`;
    }
  } finally {
    if (state.sequence === accountRepositoryLoadSequence) state.loading = false;
  }
}

async function applyPendingAccountRepository() {
  const pending = pendingAccountRepository;
  pendingAccountRepository = null;
  if (!pending) return;
  const identity = currentAccount?.providers?.find((item) => item.id === pending.identityId);
  setImportMode(identity?.provider || 'github', { load:false });
  $('scm-identity').value = pending.identityId;
  toggleImportPopover(true);
  await ghLoadRepos();
  if (!pending.repository || !ghRepoMap[pending.repository.full_name]) return;
  $('gh-repo').value = pending.repository.full_name;
  await $('gh-repo').onchange();
}

$('scm-identity').onchange = () => ghLoadRepos();

$('btn-gh-disconnect').onclick = async () => {
  const resp = await fetch(appUrl('/api/auth/logout'), {
    method: 'POST',
    headers: csrfHeaders(),
  });
  if (!resp.ok) return;
  currentAccount = null;
  csrfToken = '';
  ghRepoMap = {};
  updateAccountUI();
  closeAllAccountPanels();
  show('gh-not-connected');
  hide('gh-browse');
  importShowError('');
  $('gh-repo').innerHTML = '<option value="">── 選擇 repo ──</option>';
  $('gh-branch').innerHTML = '<option value="">── 先選 repo ──</option>';
  $('gh-branch').disabled = true;
  $('gh-file').innerHTML = '<option value="">── 先選分支 ──</option>';
  $('gh-file').disabled = true;
  refreshSourceIdentityOptions();
};

restoreAuthSession().catch(() => updateAccountUI());

$('gh-repo').onchange = async () => {
  const fullName = $('gh-repo').value;
  const branchSel = $('gh-branch');
  const fileSel = $('gh-file');
  branchSel.innerHTML = '<option value="">載入中…</option>';
  branchSel.disabled = true;
  fileSel.innerHTML = '<option value="">── 先選分支 ──</option>';
  fileSel.disabled = true;
  if (!fullName) {
    branchSel.innerHTML = '<option value="">── 先選 repo ──</option>';
    return;
  }
  const repo = ghRepoMap[fullName];
  const identity = getSelectedSourceIdentity();
  importShowError('');
  try {
    const path = identity.provider === 'gitlab'
      ? `/api/gitlab/projects/${encodeURIComponent(repo.id)}/branches`
      : `/api/github/repos/${encodeURIComponent(repo.owner)}/${encodeURIComponent(repo.name)}/branches`;
    const branches = await ghFetch(`${path}?identity_id=${encodeURIComponent(identity.id)}`);
    branchSel.innerHTML = '';
    branches.forEach((b) => {
      const opt = document.createElement('option');
      opt.value = b;
      opt.textContent = b;
      if (b === repo.default_branch) opt.selected = true;
      branchSel.appendChild(opt);
    });
    branchSel.disabled = false;
    branchSel.onchange();
  } catch (err) {
    importShowError(err.message);
    branchSel.innerHTML = '<option value="">── 先選 repo ──</option>';
  }
};

$('gh-branch').onchange = async () => {
  const fullName = $('gh-repo').value;
  const branch = $('gh-branch').value;
  const fileSel = $('gh-file');
  fileSel.innerHTML = '<option value="">載入中…</option>';
  fileSel.disabled = true;
  if (!fullName || !branch) return;
  const repo = ghRepoMap[fullName];
  const identity = getSelectedSourceIdentity();
  importShowError('');
  try {
    const path = identity.provider === 'gitlab'
      ? `/api/gitlab/projects/${encodeURIComponent(repo.id)}/files`
      : `/api/github/repos/${encodeURIComponent(repo.owner)}/${encodeURIComponent(repo.name)}/files`;
    const files = await ghFetch(`${path}?branch=${encodeURIComponent(branch)}&identity_id=${encodeURIComponent(identity.id)}`);
    fileSel.innerHTML = '<option value="">── 選擇檔案 ──</option>';
    files.forEach((p) => {
      const opt = document.createElement('option');
      opt.value = p;
      opt.textContent = p;
      fileSel.appendChild(opt);
    });
    fileSel.disabled = files.length === 0;
    if (files.length === 0) importShowError('這個分支裡找不到 .py 檔案');
  } catch (err) {
    importShowError(err.message);
    fileSel.innerHTML = '<option value="">── 先選分支 ──</option>';
  }
};

$('gh-file').onchange = async () => {
  const fullName = $('gh-repo').value;
  const branch = $('gh-branch').value;
  const path = $('gh-file').value;
  importShowError('');
  if (!path) return;
  const repo = ghRepoMap[fullName];
  const identity = getSelectedSourceIdentity();
  try {
    const endpoint = identity.provider === 'gitlab'
      ? `/api/gitlab/projects/${encodeURIComponent(repo.id)}/content`
      : `/api/github/repos/${encodeURIComponent(repo.owner)}/${encodeURIComponent(repo.name)}/content`;
    const fileData = await ghFetch(`${endpoint}?path=${encodeURIComponent(path)}&branch=${encodeURIComponent(branch)}&identity_id=${encodeURIComponent(identity.id)}`);
    setPendingImport(fileData.content, path.split('/').pop());
  } catch (err) {
    importShowError(err.message);
  }
};

$('btn-analyze').onclick = async () => {
  const source = $('source-code').value.trim();
  $('analyze-error').style.display = 'none';
  if (!source) {
    $('analyze-error').textContent = '請先貼上程式碼';
    $('analyze-error').style.display = 'block';
    return;
  }
  $('btn-analyze').disabled = true;
  $('btn-analyze').textContent = '分析中…';
  try {
    const resp = await fetch(appUrl('/api/analyze'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ source_code: source }),
    });
    const data = await resp.json();
    if (!resp.ok) throw new Error(data.detail || '分析失敗');
    analyzeResult = data;
    selectedFuncIdx = 0;
    lockCurrentSourceCode(source);
    renderStep1FuncPicker();
    renderConfigStep();
    highlightLockedFunction(analyzeResult.functions[selectedFuncIdx].name);
  } catch (err) {
    $('analyze-error').textContent = err.message;
    $('analyze-error').style.display = 'block';
  } finally {
    $('btn-analyze').disabled = false;
    $('btn-analyze').textContent = '分析程式碼';
  }
};

function renderStep1FuncPicker() {
  const sel = $('func-select');
  sel.innerHTML = '';
  analyzeResult.functions.forEach((f, i) => {
    const opt = document.createElement('option');
    opt.value = i;
    opt.textContent = f.name;
    sel.appendChild(opt);
  });
  sel.value = selectedFuncIdx;
  sel.onchange = () => {
    selectedFuncIdx = Number(sel.value);
    renderConfigStep();
    highlightLockedFunction(analyzeResult.functions[selectedFuncIdx].name);
  };

  if (analyzeResult.warning) {
    $('analyze-warning').textContent = analyzeResult.warning;
    $('analyze-warning').style.display = 'block';
  } else {
    $('analyze-warning').style.display = 'none';
  }

  $('summary-line').textContent =
    `偵測到 ${analyzeResult.decision_count} 個判斷式，共 ${analyzeResult.condition_count} 個條件。`;

  $('step1-func-picker').classList.remove('hidden');
}

function boundsToBoolRestrict(bounds) {
  if (bounds && bounds[0] === 1 && bounds[1] === 1) return 'true';
  if (bounds && bounds[0] === 0 && bounds[1] === 0) return 'false';
  return 'any';
}

function renderConfigStep() {
  const fn = analyzeResult.functions[selectedFuncIdx];
  $('step2-target-label').textContent = `測試對象：${fn.signature}`;
  refreshLockedCodeEditor();
  $('param-table').querySelector('tbody').innerHTML = '';
  const freeVars = new Set(fn.free_vars || []);
  Object.entries(fn.param_types).forEach(([name, typ]) => {
    addParamRow({
      name, typ, lo: '', hi: '', boolRestrict: 'any',
      nameEditable: false, isFreeVar: freeVars.has(name),
    });
  });
  parsedRequirements = [];
  requirementAmbiguities = [];
  renderParsedRequirements();
  if (!currentEnvId) restoreRequirementDraft();
}

$('domain-context').addEventListener('input', () => {
  saveRequirementDraft();
  renderParsedRequirements();
});

function numericBoundCellsHTML(name, typ, lo, hi) {
  const mode = typ === 'float' ? 'decimal' : 'numeric';
  return `
    <td><input data-param="${escapeHtml(name)}" class="param-min param-numeric" type="text" inputmode="${mode}" data-numtype="${typ}" value="${escapeHtml(String(lo))}" /></td>
    <td><input data-param="${escapeHtml(name)}" class="param-max param-numeric" type="text" inputmode="${mode}" data-numtype="${typ}" value="${escapeHtml(String(hi))}" /></td>
  `;
}

function boolRestrictCellHTML(name, boolRestrict) {
  return `
    <td colspan="2">
      <select data-param="${escapeHtml(name)}" class="param-bool-restrict">
        <option value="any" ${boolRestrict === 'any' ? 'selected' : ''}>不限制</option>
        <option value="true" ${boolRestrict === 'true' ? 'selected' : ''}>是</option>
        <option value="false" ${boolRestrict === 'false' ? 'selected' : ''}>否</option>
      </select>
    </td>
  `;
}

function filterNumericInput(el) {
  const isFloat = el.dataset.numtype === 'float';
  let v = el.value.replace(isFloat ? /[^0-9.-]/g : /[^0-9-]/g, '');
  v = v.replace(/(?!^)-/g, '');
  if (isFloat) {
    const parts = v.split('.');
    if (parts.length > 2) v = parts[0] + '.' + parts.slice(1).join('');
  }
  if (v !== el.value) {
    const pos = el.selectionStart - (el.value.length - v.length);
    el.value = v;
    el.setSelectionRange(Math.max(0, pos), Math.max(0, pos));
  }
}

function addParamRow({ name = '', typ = 'int', lo = '', hi = '', boolRestrict = 'any', nameEditable = true, isFreeVar = false } = {}) {
  const tbody = $('param-table').querySelector('tbody');
  const tr = document.createElement('tr');
  tbody.appendChild(tr);
  renderParamRowCells(tr, { name, typ, lo, hi, boolRestrict, nameEditable, isFreeVar });
  if (nameEditable) tr.querySelector('.param-name-input').focus();
  return tr;
}

function renderParamRowCells(tr, { name, typ, lo, hi, boolRestrict, nameEditable, isFreeVar }) {
  const freeVarBadge = isFreeVar ? ' <span class="gap-status-badge uncovered" title="函式簽名沒有宣告這個參數">非參數</span>' : '';
  const nameCell = nameEditable
    ? `<input type="text" class="param-name-input" value="${escapeHtml(name)}" placeholder="變數名稱" />`
    : `<code>${escapeHtml(name)}</code>${freeVarBadge}`;
  const boundCells = typ === 'bool'
    ? boolRestrictCellHTML(name, boolRestrict)
    : numericBoundCellsHTML(name, typ, lo, hi);

  tr.innerHTML = `
    <td>${nameCell}</td>
    <td>
      <select data-param="${escapeHtml(name)}" class="param-type">
        <option value="int" ${typ === 'int' ? 'selected' : ''}>整數</option>
        <option value="bool" ${typ === 'bool' ? 'selected' : ''}>布林</option>
        <option value="float" ${typ === 'float' ? 'selected' : ''}>浮點數</option>
      </select>
    </td>
    ${boundCells}
    <td><button type="button" class="param-remove-btn" aria-label="刪除這個變數" title="刪除">×</button></td>
  `;

  const typeSel = tr.querySelector('.param-type');
  typeSel.onchange = () => {
    renderParamRowCells(tr, {
      name: typeSel.dataset.param, typ: typeSel.value, lo: '', hi: '', boolRestrict: 'any',
      nameEditable, isFreeVar,
    });
  };
  tr.querySelectorAll('.param-numeric').forEach((el) => {
    el.addEventListener('input', () => filterNumericInput(el));
  });
  if (nameEditable) {
    const nameInput = tr.querySelector('.param-name-input');
    nameInput.addEventListener('input', () => {
      const v = nameInput.value.trim();
      tr.querySelectorAll('[data-param]').forEach((el) => { el.dataset.param = v; });
    });
    nameInput.focus();
  }
  tr.querySelector('.param-remove-btn').onclick = () => tr.remove();
}

$('btn-add-param').onclick = () => addParamRow({ nameEditable: true });

$('btn-to-config').onclick = () => goToStep(2);
$('btn-back-source').onclick = () => goToStep(1);

$('btn-suggest-params').onclick = async () => {
  const errEl = $('suggest-params-error');
  errEl.classList.add('hidden');
  const active = getActiveLlm();
  if (!active) {
    errEl.textContent = '尚未設定任何 AI 供應商，請先到左側「設定」頁面設定';
    errEl.classList.remove('hidden');
    return;
  }
  const requirements = $('domain-context').value.trim();
  if (!requirements) {
    errEl.textContent = '請先用自然語言輸入需求規格，再讓 AI 轉換參數範圍';
    errEl.classList.remove('hidden');
    return;
  }
  let parameterNames = [];
  document.querySelectorAll('#param-table tbody .param-type').forEach((el) => {
    const name = el.dataset.param.trim();
    if (name) parameterNames.push(name);
  });
  if (!parameterNames.length) {
    parameterNames = Object.keys(analyzeResult.functions[selectedFuncIdx].param_types);
  }
  const btn = $('btn-suggest-params');
  const originalHtml = btn.innerHTML;
  btn.disabled = true;
  btn.textContent = 'AI 生成中…';
  try {
    const payload = {
      requirements,
      parameter_names: parameterNames,
      llm: buildLlmPayload(active.provider, active.model),
    };
    const [paramsResp, requirementsResp] = await Promise.all([
      fetch(appUrl('/api/suggest-params'), {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      }),
      fetch(appUrl('/api/parse-requirements'), {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      }),
    ]);
    const data = await paramsResp.json();
    const requirementData = await requirementsResp.json();
    if (!paramsResp.ok) throw new Error(data.detail || 'AI 參數轉換失敗');
    if (!requirementsResp.ok) throw new Error(requirementData.detail || 'AI 需求解析失敗');

    parsedRequirements = requirementData.requirements || [];
    requirementAmbiguities = requirementData.ambiguities || [];
    renderParsedRequirements();
    switchToRequirementsTab();
    saveRequirementDraft();

    const existingNames = new Set(
      Array.from(document.querySelectorAll('#param-table tbody .param-type'))
        .map((el) => el.dataset.param.trim())
    );
    const fn = analyzeResult.functions[selectedFuncIdx];
    const freeVars = new Set(fn.free_vars || []);
    parameterNames.forEach((name) => {
      if (existingNames.has(name)) return;
      addParamRow({
        name,
        typ: data.domain_types[name] || fn.param_types[name] || 'int',
        lo: '', hi: '', boolRestrict: 'any',
        nameEditable: false,
        isFreeVar: freeVars.has(name),
      });
    });
    document.querySelectorAll('#param-table tbody tr').forEach((row) => {
      const typeSel = row.querySelector('.param-type');
      const name = typeSel.dataset.param;
      const typ = data.domain_types[name] || typeSel.value;
      const bounds = data.domain_bounds[name];
      renderParamRowCells(row, {
        name, typ,
        lo: bounds ? bounds[0] : '',
        hi: bounds ? bounds[1] : '',
        boolRestrict: boundsToBoolRestrict(bounds),
        nameEditable: !!row.querySelector('.param-name-input'),
        isFreeVar: !!row.querySelector('.gap-status-badge'),
      });
    });
    if (currentEnvId) {
      const snapshot = collectParamState();
      const saveResp = await fetch(appUrl(`/api/environments/${currentEnvId}/source`), {
        method:'PUT', headers:csrfHeaders({'Content-Type':'application/json'}),
        body:JSON.stringify({
          source_code:lockedSourceCode || $('source-code').value,
          func_name:fn.name, func_signature:fn.signature,
          domain_context:requirements,
          domain_types:snapshot.domain_types,
          domain_bounds:snapshot.domain_bounds,
          parsed_requirements:parsedRequirements,
        }),
      });
      if (!saveResp.ok) {
        const saveData=await saveResp.json();
        throw new Error(saveData.detail || '儲存需求版本失敗');
      }
      await refreshRequirementVersionsPicker(currentEnvId);
    }
  } catch (err) {
    errEl.textContent = err.message;
    errEl.classList.remove('hidden');
  } finally {
    btn.disabled = false;
    btn.innerHTML = originalHtml;
  }
};

function paramBoundsAreComplete() {
  const errEl = $('suggest-params-error');
  errEl.classList.add('hidden');
  const missing = [];
  document.querySelectorAll('#param-table tbody tr').forEach((row) => {
    const typeEl = row.querySelector('.param-type');
    const name = typeEl.dataset.param.trim();
    if (!name || typeEl.value === 'bool') return;
    const lo = row.querySelector('.param-min').value.trim();
    const hi = row.querySelector('.param-max').value.trim();
    if (lo === '' || hi === '') missing.push(name);
  });
  if (missing.length) {
    errEl.textContent = `需求尚未定義以下參數的範圍：${missing.join('、')}。請補充需求後重新轉換，或人工填寫。`;
    errEl.classList.remove('hidden');
    return false;
  }
  return true;
}

function collectParamState() {
  const domain_types = {};
  const domain_bounds = {};
  document.querySelectorAll('#param-table tbody tr').forEach((row) => {
    const name = row.querySelector('.param-type').dataset.param.trim();
    if (!name) return;
    const typ = row.querySelector('.param-type').value;
    domain_types[name] = typ;
    if (typ === 'bool') {
      const restrict = row.querySelector('.param-bool-restrict').value;
      if (restrict === 'true') domain_bounds[name] = [1, 1];
      else if (restrict === 'false') domain_bounds[name] = [0, 0];
    } else {
      const loText = row.querySelector('.param-min').value.trim();
      const hiText = row.querySelector('.param-max').value.trim();
      if (loText === '' || hiText === '') return;
      const lo = Number(loText);
      const hi = Number(hiText);
      domain_bounds[name] = [lo, hi];
    }
  });
  return { domain_types, domain_bounds };
}

// 新環境的名稱：有選函式用函式名，否則用匯入的檔名，再不然就是「未命名程式」
let sourceLabel = null;

async function saveEnvironmentSnapshot() {
  // 沒選測試函式也能存：只存程式碼與需求，函式欄位留空（送測試生成時才要求一定要選）
  const fn = analyzeResult && lockedSourceCode ? analyzeResult.functions[selectedFuncIdx] : null;
  const { domain_types, domain_bounds } = fn ? collectParamState() : { domain_types: {}, domain_bounds: {} };
  const sourceCode = $('source-code').value;
  const domainContext = $('domain-context').value.trim();
  if (!currentEnvId) {
    const name = fn ? fn.name : ((sourceLabel || '').replace(/\.py$/i, '').trim() || '未命名程式');
    const envResp = await fetch(appUrl('/api/environments'), {
      method: 'POST',
      headers: csrfHeaders({ 'Content-Type': 'application/json' }),
      body: JSON.stringify({
        name,
        source_code: sourceCode,
        func_name: fn ? fn.name : '',
        func_signature: fn ? fn.signature : '',
        domain_context: domainContext,
        domain_types,
        domain_bounds,
        parsed_requirements: parsedRequirements,
        test_type: selectedTestType,
      }),
    });
    const envData = await envResp.json();
    if (!envResp.ok) throw new Error(envData.detail || '建立環境失敗');
    currentEnvId = envData.env_id;
  } else {
    const putResp = await fetch(appUrl(`/api/environments/${currentEnvId}/source`), {
      method: 'PUT',
      headers: csrfHeaders({ 'Content-Type': 'application/json' }),
      body: JSON.stringify({
        source_code: sourceCode,
        func_name: fn ? fn.name : '',
        func_signature: fn ? fn.signature : '',
        domain_context: domainContext,
        domain_types,
        domain_bounds,
        parsed_requirements: parsedRequirements,
      }),
    });
    const putData = await putResp.json();
    if (!putResp.ok) throw new Error(putData.detail || '更新環境失敗');
  }
  codeSlideEnvironmentCache = null;
  renderCodeSlideDrawer(); // 新環境／更新時間立刻反映在抽屜
}

function showSaveToast() {
  const toast = $('save-toast');
  clearTimeout(showSaveToast._hideTimer);
  toast.classList.remove('hidden', 'show');
  void toast.offsetWidth;
  toast.classList.add('show');
  showSaveToast._hideTimer = setTimeout(() => toast.classList.add('hidden'), 1300);
}

$('btn-save-source').onclick = async () => {
  if (!$('source-code').value.trim()) {
    setCodeAnalyzeStatus('沒有程式碼可以儲存', 'error');
    return;
  }
  const btn = $('btn-save-source');
  btn.disabled = true;
  try {
    await saveEnvironmentSnapshot();
    await refreshVersionsTab(currentEnvId);
    showSaveToast();
  } catch (err) {
    setCodeAnalyzeStatus(`儲存失敗：${err.message}`, 'error');
  } finally {
    btn.disabled = false;
  }
};

$('btn-generate').onclick = async () => {
  $('generate-error').style.display = 'none';

  if (!paramBoundsAreComplete()) return;

  if ($('use-mock').checked) {
    loadMockResult();
    return;
  }

  const active = getActiveLlm();
  if (!active) {
    $('generate-error').textContent = '尚未設定任何 AI 供應商，請先到左側「設定」頁面設定';
    $('generate-error').style.display = 'block';
    return;
  }
  if (!ENGINE_SUPPORTED_PROVIDERS.includes(active.provider)) {
    $('generate-error').textContent = '目前引擎不支援「目前使用的 AI」選到的這個供應商，請到「設定」頁面換一個';
    $('generate-error').style.display = 'block';
    return;
  }

  $('btn-generate').disabled = true;
  try {
    await saveEnvironmentSnapshot();

    const resp = await fetch(appUrl(`/api/environments/${currentEnvId}/runs`), {
      method: 'POST',
      headers: csrfHeaders({ 'Content-Type': 'application/json' }),
      body: JSON.stringify({
        max_iterations: 40,
        llm: buildLlmPayload(active.provider, active.model),
        loop_b_enabled: true,
      }),
    });
    const data = await resp.json();
    if (!resp.ok) throw new Error(typeof data.detail === 'string' ? data.detail : JSON.stringify(data.detail));
    currentJobId = data.ifl_job_id;
    currentRunId = data.run_id;
    await showPersistentReportForEnv(currentEnvId);
    loadVizEvents([], 'live');
    switchCodeTab('locked');
    goToStep(4);
    openStream(currentJobId);
  } catch (err) {
    $('generate-error').textContent = err.message;
    $('generate-error').style.display = 'block';
  } finally {
    $('btn-generate').disabled = false;
  }
};

function logToConsole(line) {
  const el = $('progress-console');
  const time = new Date().toLocaleTimeString('zh-TW', { hour12: false });
  el.textContent += `[${time}] ${line}\n`;
  el.scrollTop = el.scrollHeight;
}

const LOOP_B_STOP_REASON_LABELS = {
  BASELINE_ALREADY_KILLS_GUIDANCE_MUTANT: '基本套件已經殺得死，不用補',
  CANDIDATE_BUDGET_EXHAUSTED: '候選案例預算用完',
  UNMAPPED_MUTANT: '無法對應到明確的條件',
  MUTANT_KILLED: '已補上能殺死此變異的案例',
  PER_MUTANT_ATTEMPT_BUDGET_EXHAUSTED: '嘗試次數用完仍未成功',
  REPEATED_NO_PROGRESS: '連續多次沒有進展，提前放棄',
  LLM_UNAVAILABLE: 'LLM 呼叫失敗',
  NOT_APPLICABLE: '此變異不適用（前置條件不合格）',
};

const LOOP_B_STATUS_LABELS = {
  pending: 'Pending', running: 'Running', killed: 'Killed',
  not_killed: 'Not Killed :(', skipped: 'Skipped',
};

const LOOP_B_GAP_LABELS = {
  MUTANT_KILLED: '成功殺死變異',
  DUPLICATE: '重複的輸入',
  INVALID_INPUT: '輸入不合法',
  ORIGINAL_FAILED: '原始程式執行失敗',
  NOT_REACHED: '沒有執行到目標條件',
  REACHED_NOT_INFECTED: '執行到了，但條件值沒被影響',
  INFECTED_NOT_PROPAGATED: '條件值變了，但輸出沒有跟著變',
  OUTPUT_DIFFERENT_NO_ASSERTION: '輸出有差異，但無法確立成有效斷言',
  UNKNOWN: '無法分類',
};

const LOOP_B_STAGE_CAPTIONS = {
  1: '鎖定目標：選定下一個要處理的變異體',
  2: '生成候選：呼叫 LLM 產生能區分原始/變異版本的輸入',
  3: '驗證殺傷力：實際執行原始與變異版本，比對輸出並判定',
};

function renderTestCaseTableRows(caseObj) {
  const clean = Object.fromEntries(
    Object.entries(caseObj || {}).filter(([k]) => !k.startsWith('_'))
  );
  return Object.entries(clean).map(([k, v]) => {
    const isBool = typeof v === 'boolean';
    const valueText = isBool ? (v ? 'True' : 'False') : String(v);
    return `<tr><td class="vc-var">${escapeHtml(k)}</td>` +
      `<td class="${isBool ? 'vc-bool' : ''}">${escapeHtml(valueText)}</td></tr>`;
  }).join('');
}

function renderLoopBPanel(loopB) {
  [1,2,3].forEach((stage) => {
    const node = $(`viz-loopb-stage-${stage}`);
    node.classList.toggle('active', loopB.activeStage === stage);
    node.classList.toggle('done', loopB.activeStage != null && stage < loopB.activeStage);
  });
  $('viz-loopb-caption').textContent = loopB.activeStage
    ? LOOP_B_STAGE_CAPTIONS[loopB.activeStage] : '等待第一個變異體開始處理…';

  const active = loopB.activeMutantId ? loopB.mutants[loopB.activeMutantId] : null;
  $('loopb-current-main').textContent = active
    ? `${escapeHtml(active.mutant_id)}${active.operator ? ` · ${escapeHtml(active.operator)}` : ''}${active.condition_id ? ` · 目標條件 ${escapeHtml(active.condition_id)}` : ''}`
    : '尚未開始';
  $('loopb-current-sub').textContent = active && active.status === 'running'
    ? `第 ${active.attempts || 0}/${active.maxAttempts || '?'} 次嘗試・已評估 ${active.candidates} 個候選案例`
    : '';

  const killedCount = loopB.order.filter((id) => loopB.mutants[id].status === 'killed').length;
  const total = loopB.order.length;
  $('loopb-summary').textContent = total
    ? `共 ${total} 個變異體，已處理 ${loopB.order.filter((id) => loopB.mutants[id].status !== 'pending').length} 個，成功補上 ${killedCount} 個殺死案例`
    : '等待第一個變異體開始處理…';
  $('loopb-mutant-list').innerHTML = loopB.order.map((id) => {
    const m = loopB.mutants[id];
    const statusLabel = LOOP_B_STATUS_LABELS[m.status] || m.status;
    const reasonLabel = m.reason ? (LOOP_B_STOP_REASON_LABELS[m.reason] || m.reason) : '';
    const isActive = m.status === 'running';
    const detail = isActive
      ? `第 ${m.attempts || 0}/${m.maxAttempts || '?'} 次嘗試・已評估 ${m.candidates} 個候選案例`
        + (m.lastGapClassification ? `・最新結果：${escapeHtml(LOOP_B_GAP_LABELS[m.lastGapClassification] || m.lastGapClassification)}` : '')
      : (reasonLabel ? `原因：${escapeHtml(reasonLabel)}` : '');
    return `<div class="loopb-mutant">
      <div class="loopb-mutant-head">
        <span class="loopb-mutant-title" title="${escapeHtml(id)}">${escapeHtml(id)}${m.operator ? ` · ${escapeHtml(m.operator)}` : ''}</span>
        <span class="loopb-status-badge ${escapeHtml(m.status)}">${escapeHtml(statusLabel)}</span>
      </div>
      ${m.condition_id ? `<div class="loopb-mutant-sub">目標條件：${escapeHtml(m.condition_id)}${m.total ? `（第 ${m.index}/${m.total} 個）` : ''}</div>` : ''}
      ${detail ? `<div class="loopb-mutant-detail">${detail}</div>` : ''}
    </div>`;
  }).join('') || '<div class="viz-empty">尚未開始</div>';

  const feed = loopB.candidatesFeed;
  $('loopb-candidates').innerHTML = feed.length
    ? [...feed].reverse().slice(0, 8).map((c) => {
        const label = LOOP_B_GAP_LABELS[c.gap_classification] || c.gap_classification || '未知';
        const table = c.canonicalInput
          ? `<table class="viz-candidate-table"><tbody>${renderTestCaseTableRows(c.canonicalInput)}</tbody></table>`
          : '';
        return `<div class="viz-candidate">
          <div class="viz-candidate-head">
            <span>${escapeHtml(c.mutant_id)} · 第 ${c.attempt || '?'} 次嘗試</span>
            <span class="viz-candidate-status" style="${c.accepted_to_suite ? 'color:#15803d' : ''}">${c.accepted_to_suite ? '✓ 已採用' : escapeHtml(label)}</span>
          </div>
          <div class="viz-candidate-values">${escapeHtml(label)}${c.rejection_reason ? ` ・ ${escapeHtml(c.rejection_reason)}` : ''}</div>
          ${table}
        </div>`;
      }).join('')
    : '<div class="viz-empty">候選案例評估結果會隨處理逐步出現</div>';
}

function openStream(jobId) {
  $('progress-console').textContent = '';
  $('progress-console-details').open = false;
  ws = new WebSocket(appWebSocketUrl(`/api/jobs/${jobId}/stream`));
  ws.onmessage = (ev) => {
    let msg;
    try { msg = JSON.parse(ev.data); } catch { logToConsole(ev.data); return; }
    logToConsole(JSON.stringify(msg));
    if (msg.type === 'pipeline_event') {
      const event = msg.event || {};
      appendLiveVizEvent({
        schema_version:1,
        sequence:event.sequence,
        type:event.event_type,
        layer:event.layer,
        stage:event.stage,
        iteration:event.payload?.iteration ?? undefined,
        payload:event.payload || {},
      });
    } else if (msg.type === 'progress') {
      const iter = msg.iteration || 0;
      const max = msg.max_iterations || 0;
      const testCount = msg.test_case_count || 0;
      $('pbar').classList.remove('indeterminate');
      $('pbar').style.width = max ? Math.min(100, Math.round((100 * iter) / max)) + '%' : '10%';
      $('progress-text').textContent = iter > 0
        ? `修正第 ${iter} 輪（上限 ${max} 輪）・已測試 ${testCount} 組…`
        : `產生初始測試中…（已測試 ${testCount} 組）`;
    } else if (msg.type === 'status') {
      $('progress-text').textContent = '引擎啟動中…';
    } else if (msg.type === 'done') {
      if (msg.status === 'succeeded') {
        finishLiveVisualization(jobId);
      } else {
        showProgressError(`生成未完成：${msg.error || msg.status}`);
      }
    } else if (msg.type === 'error') {
      showProgressError(msg.detail || '連線發生錯誤');
    }
  };
  ws.onerror = () => {
    logToConsole('WebSocket 連線發生錯誤');
    showProgressError('與伺服器的連線中斷了，請重新開始');
  };
}

function showProgressError(text) {
  $('progress-text').textContent = text;
  $('pbar').classList.remove('indeterminate');
  if (vizReplay.mode === 'live') appendLiveVizEvent(vizEvent('run_failed', null, 'failed', vizReplay.state.iteration, {message:text}));
}

async function cancelCurrentGeneration() {
  if (currentJobId) {
    await fetch(appUrl(`/api/jobs/${currentJobId}`), {
      method: 'DELETE', headers: csrfHeaders(),
    }).catch(() => {});
  }
  if (ws) { ws.close(); ws = null; }
  currentJobId = null;
  $('pbar').classList.add('indeterminate');
  $('pbar').style.width = '0%';
  goToStep(2);
}
$('btn-cancel').onclick = cancelCurrentGeneration;
$('btn-cancel-loopb').onclick = cancelCurrentGeneration;

async function stopCurrentGeneration() {
  if (!currentRunId) return;
  const btn = $('replay-stop');
  btn.disabled = true;
  try {
    const resp = await fetch(appUrl(`/api/runs/${currentRunId}/cancel`), {
      method: 'POST', headers: csrfHeaders(),
    });
    const data = await resp.json();
    if (!resp.ok) throw new Error(data.detail || '停止測試失敗');
    if (ws) { ws.close(); ws = null; }
    currentJobId = null;
    if (currentEnvId) await refreshRunPicker(currentEnvId);
    switchCodeTab('report');
    goToStep(5);
  } catch (err) {
    alert(err.message);
  } finally {
    btn.disabled = false;
  }
}
$('replay-stop').onclick = stopCurrentGeneration;

async function loadResult(jobId) {
  const resp = await fetch(appUrl(`/api/jobs/${jobId}/result`));
  const data = await resp.json();
  if (!resp.ok) {
    showProgressError(data.detail || '取得結果失敗');
    return;
  }
  renderRunData(data.summary, data.raw);
  vizReplay.latestRaw = data.raw;
  const hadRealtimeEvents = vizReplay.mode === 'live' &&
    vizReplay.events.some((event) => event.type === 'obligations_created');
  if (hadRealtimeEvents) {
    goToStep(5);
    switchCodeTab('report');
  } else {
    loadVizEvents(synthesizeVizEvents(data.raw), 'evidence', true);
    switchCodeTab('locked');
    goToStep(4);
  }
  if (currentEnvId) refreshRunPicker(currentEnvId);
}

function conditionRequirementMatches(expression, requirementsList = parsedRequirements) {
  const identifiers = (expression.match(/[A-Za-z_]\w*/g) || [])
    .filter((x) => !['and', 'or', 'not', 'true', 'false', 'True', 'False'].includes(x));
  const variables = [...new Set(identifiers)];
  const expressionNumbers = expression.match(/-?\d+(?:\.\d+)?/g) || [];
  return requirementsList.filter((req) => {
    if (req.category !== 'behavior') return false;
    const reqParams = req.parameters || [];
    if (!variables.length || !variables.every((name) => reqParams.includes(name))) return false;
    if (!expressionNumbers.length) return true;
    const reqText = `${req.statement || ''} ${req.source_quote || ''}`;
    const reqNumbers = reqText.match(/-?\d+(?:\.\d+)?/g) || [];
    return expressionNumbers.every((n) => reqNumbers.includes(n));
  });
}

function buildRequirementTrace(raw, requirementsList = parsedRequirements) {
  const gaps = Object.entries(raw.gap_coverage_map || {}).map(([key, info]) => ({ key, ...info }));
  const byCondition = {};
  gaps.forEach((gap) => {
    const cid = gap.condition_id || gap.key;
    (byCondition[cid] ||= []).push(gap);
  });
  const traceByGap = {};
  let traceCovered = 0;
  Object.values(byCondition).forEach((conditionGaps) => {
    const expression = conditionGaps[0].condition_expr || conditionGaps[0].condition_id || '';
    const requirements = conditionRequirementMatches(expression, requirementsList);
    const structurallyCovered = conditionGaps.every((gap) => gap.status === 'covered');
    if (structurallyCovered && requirements.length) traceCovered += 1;
    conditionGaps.forEach((gap) => { traceByGap[gap.key] = requirements; });
  });
  const total = Object.keys(byCondition).length;
  return {
    traceByGap, total, traceCovered,
    percentage: total ? Math.round((traceCovered / total) * 1000) / 10 : 0,
  };
}

function buildConditionByMutant(raw) {
  const conditionByMutant = {};
  (raw.visualization_events || []).forEach((event) => {
    if (event.event_type !== 'mutant_selected') return;
    const p = event.payload || {};
    if (p.mutant_id && p.condition_id && !conditionByMutant[p.mutant_id]) {
      conditionByMutant[p.mutant_id] = p.condition_id;
    }
  });
  return conditionByMutant;
}

function buildLoopBReinforcementMap(raw) {
  const guidance = raw.loop_b_evidence?.guidance || [];
  if (!guidance.length) return {};
  const conditionByMutant = buildConditionByMutant(raw);
  const map = {};
  guidance.forEach((row) => {
    if (!row.accepted_test) return;
    const condId = row.condition_id || conditionByMutant[row.mutant_id];
    if (!condId || map[condId]) return;
    map[condId] = { mutantId: row.mutant_id, testCase: row.accepted_test };
  });
  return map;
}

function buildLoopBFailedMap(raw) {
  const guidance = raw.loop_b_evidence?.guidance || [];
  if (!guidance.length) return {};
  const conditionByMutant = buildConditionByMutant(raw);
  const map = {};
  guidance.forEach((row) => {
    if (row.accepted_test || row.baseline_killed !== false) return;
    const condId = row.condition_id || conditionByMutant[row.mutant_id];
    if (!condId || map[condId]) return;
    map[condId] = { mutantId: row.mutant_id, stopReason: row.stop_reason };
  });
  return map;
}

function renderRunData(summary, raw, requirementsList = parsedRequirements) {
  const requirementTrace = buildRequirementTrace(raw, requirementsList);
  const headlineEl = $('result-headline');
  const traceComplete = requirementTrace.total === 0 || requirementTrace.traceCovered === requirementTrace.total;
  const rawComplete = summary.coverage_pct >= 100;
  headlineEl.textContent = summary.converged && (!rawComplete || !traceComplete)
    ? `可行 obligations 已完成；Raw MC/DC ${summary.coverage_pct}%，需求追溯 ${requirementTrace.percentage}%`
    : summary.headline;
  headlineEl.className = 'headline ' +
    (summary.converged && rawComplete && traceComplete ? 'ok' : 'warn');
  $('stat-coverage').textContent = summary.coverage_pct + '%';
  $('stat-feasible-coverage').textContent =
    (summary.feasible_coverage_pct ?? summary.coverage_pct) + '%';
  $('stat-trace-coverage').textContent = requirementTrace.total ? requirementTrace.percentage + '%' : '—';
  $('stat-cases').textContent = summary.test_case_count;
  $('stat-iters').textContent = summary.iteration_count;

  renderCasesTable(raw.test_suite || []);
  $('advanced-json').textContent = JSON.stringify(raw, null, 2);

  renderTestReport(raw, requirementTrace);
}

const GAP_STATUS_ICONS = {
  covered: '✓', infeasible: '—', gate_exhausted: '✕', uncovered: '○',
};

function renderGapCellButton(gap, reinforcement, failed) {
  if (!gap) return '<span class="report-hint" style="margin:0;">—</span>';
  const statusLabel = GAP_STATUS_LABELS[gap.status] || gap.status;
  const icon = GAP_STATUS_ICONS[gap.status] || '!';
  const marker = reinforcement
    ? '<span class="gap-reinforced-star" title="Loop B 已針對此條件補強測試案例">★</span>'
    : failed
      ? '<span class="gap-mutation-failed-triangle" title="變異體未被殺死，Loop B 補強也未成功">▲</span>'
      : '';
  return (
    `<button type="button" class="gap-cell-btn gap-status-badge ${gap.status}" ` +
    `title="${escapeHtml(statusLabel)}" aria-label="${escapeHtml(statusLabel)}" ` +
    `data-gap-direction="${gap.flip_direction}">${icon}</button>${marker}`
  );
}

function renderGapDetailBody(gap, bodyEl, requirementTrace, reinforcement, failed) {
  bodyEl.innerHTML = '';
  const matchedRequirements = requirementTrace.traceByGap[gap.key] || [];
  if (matchedRequirements.length) {
    matchedRequirements.forEach((req) => {
      const box = document.createElement('div');
      box.className = 'req-trace-box';
      box.innerHTML =
        `<div class="req-trace-id">${escapeHtml(req.id)}</div>` +
        `<div class="req-trace-statement">${escapeHtml(req.statement)}</div>`;
      bodyEl.appendChild(box);
    });
  } else {
    const trace = document.createElement('div');
    trace.className = 'gap-testcase';
    trace.textContent = '需求追溯：未建立（找不到對應的 REQ-FN，屬於需求缺口候選）';
    bodyEl.appendChild(trace);
  }

  if (reinforcement || failed || (gap.status === 'covered' && gap.test_case)) {
    const original = gap.test_case
      ? Object.fromEntries(Object.entries(gap.test_case).filter(([k]) => !k.startsWith('_')))
      : null;
    const primary = reinforcement
      ? Object.fromEntries(Object.entries(reinforcement.testCase).filter(([k]) => !k.startsWith('_')))
      : original;
    const fmt = (v) => (typeof v === 'boolean' ? (v ? 'True' : 'False') : String(v));
    const rowsHtml = primary
      ? `<table class="viz-candidate-table"><tbody>${Object.entries(primary).map(([k, v]) => {
          const isBool = typeof v === 'boolean';
          const isNum = typeof v === 'number';
          const cls = reinforcement
            ? (isBool ? 'vc-bool-reinforced' : (isNum ? 'vc-num-reinforced' : ''))
            : (isBool ? 'vc-bool' : '');
          let originalSpan = '';
          if (reinforcement && original && Object.prototype.hasOwnProperty.call(original, k)
              && fmt(original[k]) !== fmt(v)) {
            originalSpan = ` <span class="vc-original">(${escapeHtml(fmt(original[k]))})</span>`;
          }
          return `<tr><td class="vc-var">${escapeHtml(k)}</td>` +
            `<td class="${cls}">${escapeHtml(fmt(v))}${originalSpan}</td></tr>`;
        }).join('')}</tbody></table>`
      : '<div class="gap-testcase">此缺口沒有可顯示的測試案例</div>';
    const statusBadge = reinforcement
      ? '<span class="viz-candidate-status" style="color:#06b6d4">★ 已補強</span>'
      : (gap.status === 'covered' && gap.test_case)
        ? '<span class="viz-candidate-status" style="color:#15803d">✓ 已覆蓋</span>'
        : '';
    const failedBadge = failed ? '<span class="viz-candidate-status-failed">未殺死 :(</span>' : '';
    const tc = document.createElement('div');
    tc.className = 'viz-candidate';
    tc.innerHTML =
      `<div class="viz-candidate-head"><span>測試案例${failedBadge}</span>` +
      `<span class="viz-candidate-head-right">${statusBadge}</span></div>${rowsHtml}`;
    bodyEl.appendChild(tc);
  }
  if (gap.status !== 'covered') {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'btn-text-icon';
    btn.style.marginTop = '.5rem';
    btn.innerHTML =
      '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" ' +
      'stroke-linecap="round" stroke-linejoin="round"><polygon points="12 2 15.09 8.26 22 9.27 17 14.14 18.18 21.02 ' +
      '12 17.77 5.82 21.02 7 14.14 2 9.27 8.91 8.26 12 2"/></svg> AI 建議';
    btn.onclick = () => explainGap(gap, bodyEl, btn);
    bodyEl.appendChild(btn);
  }
}

const GAP_STATUS_LABELS = {
  covered: '已覆蓋',
  infeasible: '結構性不可行',
  gate_exhausted: '嘗試多次後放棄',
  uncovered: '尚未嘗試',
};

function renderTestReport(raw, requirementTrace = buildRequirementTrace(raw)) {
  const gapMap = raw.gap_coverage_map || {};
  const iterationDetails = raw.iteration_details || [];
  const gaps = Object.entries(gapMap).map(([key, info]) => ({ key, ...info }));
  gaps.sort((a, b) =>
    (a.condition_id || '').localeCompare(b.condition_id || '') ||
    (a.flip_direction || '').localeCompare(b.flip_direction || '')
  );

  const iterCountByCondition = {};
  iterationDetails.forEach((d) => {
    if (!d.gap) return;
    iterCountByCondition[d.gap] = (iterCountByCondition[d.gap] || 0) + 1;
  });

  const container = $('report-content');
  container.innerHTML = '';

  const title1 = document.createElement('div');
  title1.className = 'report-section-title';
  title1.textContent = `缺口覆蓋明細（共 ${gaps.length} 組）`;
  container.appendChild(title1);

  const reinforcementMap = buildLoopBReinforcementMap(raw);
  const failedMap = buildLoopBFailedMap(raw);
  const byCondition = new Map();
  gaps.forEach((gap) => {
    const condId = gap.condition_id || gap.key;
    if (!byCondition.has(condId)) {
      byCondition.set(condId, {
        expr: gap.condition_expr || condId, dirs: {},
        reinforcement: reinforcementMap[condId], failed: failedMap[condId],
      });
    }
    byCondition.get(condId).dirs[gap.flip_direction] = gap;
  });

  const table = document.createElement('table');
  table.className = 'gap-table';
  table.innerHTML =
    '<thead><tr><th>條件</th><th>True → False</th><th>False → True</th></tr></thead><tbody></tbody>';
  const tbody = table.querySelector('tbody');

  byCondition.forEach((group) => {
    const row = document.createElement('tr');
    row.className = 'gap-row';
    row.innerHTML =
      `<td class="gap-row-expr">${escapeHtml(group.expr)}</td>` +
      `<td>${renderGapCellButton(group.dirs.T2F, group.reinforcement, group.failed)}</td>` +
      `<td>${renderGapCellButton(group.dirs.F2T, group.reinforcement, group.failed)}</td>`;
    tbody.appendChild(row);

    const detailRow = document.createElement('tr');
    detailRow.className = 'gap-detail-row hidden';
    detailRow.innerHTML = '<td colspan="3"><div class="gap-detail-body"></div></td>';
    tbody.appendChild(detailRow);

    let openDirection = null;
    row.querySelectorAll('.gap-cell-btn').forEach((btn) => {
      btn.addEventListener('click', () => {
        const direction = btn.dataset.gapDirection;
        const gap = group.dirs[direction];
        if (!gap) return;
        if (openDirection === direction && !detailRow.classList.contains('hidden')) {
          detailRow.classList.add('hidden');
          openDirection = null;
          return;
        }
        openDirection = direction;
        detailRow.classList.remove('hidden');
        renderGapDetailBody(
          gap, detailRow.querySelector('.gap-detail-body'), requirementTrace,
          group.reinforcement, group.failed,
        );
      });
    });
  });

  container.appendChild(table);

  const title2 = document.createElement('div');
  title2.className = 'report-section-title';
  title2.textContent = '各缺口花費的迭代次數';
  container.appendChild(title2);

  const hint = document.createElement('div');
  hint.className = 'report-hint';
  hint.textContent = '算的是引擎從開始嘗試這個缺口到結束（成功或放棄）總共用掉幾次迭代，不是全域跑到第幾輪。';
  container.appendChild(hint);

  const conditionIds = [...new Set(gaps.map((g) => g.condition_id).filter(Boolean))];
  const exprByCondition = {};
  gaps.forEach((g) => { exprByCondition[g.condition_id] = g.condition_expr; });
  const maxCount = Math.max(1, ...conditionIds.map((cid) => iterCountByCondition[cid] || 0));

  if (!conditionIds.some((cid) => iterCountByCondition[cid])) {
    const empty = document.createElement('div');
    empty.className = 'report-hint';
    empty.style.margin = '0';
    empty.textContent = '這次沒有任何缺口進到迭代修正階段（可能一開始的隨機測試就已經全部覆蓋）。';
    container.appendChild(empty);
  } else {
    conditionIds.forEach((cid) => {
      const count = iterCountByCondition[cid] || 0;
      const label = exprByCondition[cid] || cid;
      const row = document.createElement('div');
      row.className = 'gap-chart-row';
      row.innerHTML =
        `<div class="gap-chart-label" title="${escapeHtml(label)}">${escapeHtml(label)}</div>` +
        `<div class="gap-chart-bar-bg"><div class="gap-chart-bar" style="width:${Math.round((count / maxCount) * 100)}%"></div></div>` +
        `<div class="gap-chart-count">${count}</div>`;
      container.appendChild(row);
    });
  }
}

async function explainGap(gap, cardEl, btn) {
  const active = getActiveLlm();
  if (!active) {
    const err = document.createElement('div');
    err.className = 'error';
    err.style.marginTop = '.5rem';
    err.textContent = '尚未設定任何 AI 供應商，請先到左側「設定」頁面設定';
    cardEl.appendChild(err);
    return;
  }
  const fn = analyzeResult.functions[selectedFuncIdx];
  btn.disabled = true;
  const original = btn.innerHTML;
  btn.textContent = '分析中…';
  try {
    const resp = await fetch(appUrl('/api/explain-gap'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        source_code: $('source-code-locked').value,
        func_name: fn.name,
        condition_expr: gap.condition_expr || gap.condition_id,
        flip_direction: gap.flip_direction,
        status: gap.status,
        llm: buildLlmPayload(active.provider, active.model),
      }),
    });
    const data = await resp.json();
    if (!resp.ok) throw new Error(data.detail || 'AI 分析失敗');
    const textEl = document.createElement('div');
    textEl.className = 'gap-explain-text';
    textEl.textContent = data.explanation;
    cardEl.appendChild(textEl);
    btn.remove();
  } catch (err) {
    const errEl = document.createElement('div');
    errEl.className = 'error';
    errEl.style.marginTop = '.5rem';
    errEl.textContent = err.message;
    cardEl.appendChild(errEl);
    btn.disabled = false;
    btn.innerHTML = original;
  }
}

function buildMockCase(domain_types) {
  const c = {};
  Object.entries(domain_types).forEach(([name, typ]) => {
    if (typ === 'bool') c[name] = Math.random() < 0.5;
    else if (typ === 'float') c[name] = Math.round(Math.random() * 10000) / 100;
    else c[name] = Math.floor(Math.random() * 100);
  });
  return c;
}

function loadMockResult() {
  const { domain_types } = collectParamState();
  const testSuite = Array.from({ length: 6 }, (_, i) => ({
    ...buildMockCase(domain_types),
    __test_id: `Tmock${i}`,
    __source: 'mock',
  }));
  const raw = {
    job_id: 'mock-' + Date.now(),
    converged: true,
    final_coverage: 1.0,
    raw_coverage: 1.0,
    feasible_coverage: 1.0,
    test_suite: testSuite,
    iteration_count: testSuite.length,
    total_tokens: 0,
    infeasible_paths: [],
    loss_history: [],
    all_generated_cases: testSuite,
    gate_exhausted_paths: [],
    failure_log: [],
    iteration_details: [],
    gap_coverage_map: {},
    decision_truth_tables: {},
    probe_records: [],
  };
  const summary = {
    converged: true,
    coverage_pct: 100.0,
    raw_coverage_pct: 100.0,
    feasible_coverage_pct: 100.0,
    test_case_count: testSuite.length,
    iteration_count: testSuite.length,
    headline: `已產生 ${testSuite.length} 組測試資料，達成 100% MC/DC 覆蓋率`,
  };
  goToStep(5);
  renderRunData(summary, raw);
  vizReplay.latestRaw = raw;
  loadVizEvents(synthesizeVizEvents(raw), 'evidence', true);
  switchCodeTab('locked');
  goToStep(4);
}

function renderCasesTable(cases) {
  const table = $('cases-table');
  const thead = table.querySelector('thead');
  const tbody = table.querySelector('tbody');
  thead.innerHTML = '';
  tbody.innerHTML = '';
  if (!cases.length) {
    tbody.innerHTML = '<tr><td>（沒有產生任何測試資料）</td></tr>';
    return;
  }
  const keys = Object.keys(cases[0]).filter((k) => !k.startsWith('_'));
  const trHead = document.createElement('tr');
  keys.forEach((k) => {
    const th = document.createElement('th');
    th.textContent = k;
    trHead.appendChild(th);
  });
  thead.appendChild(trHead);

  cases.forEach((c) => {
    const tr = document.createElement('tr');
    keys.forEach((k) => {
      const td = document.createElement('td');
      const v = c[k];
      if (typeof v === 'boolean') {
        td.innerHTML = `<span class="bool-badge">${v ? '是' : '否'}</span>`;
      } else {
        td.textContent = v;
      }
      tr.appendChild(td);
    });
    tbody.appendChild(tr);
  });
}

$('btn-back-result').onclick = () => {
  if (!analyzeResult) {
    resetAll();
    return;
  }
  goToStep(2);
};
$('btn-restart').onclick = resetAll;

// 清掉「目前環境／測試對象／執行」相關的所有狀態（不動程式碼框內容）
function resetWorkspaceState() {
  currentJobId = null;
  currentRunId = null;
  currentEnvId = null; // 之後儲存一律建立新環境，不會寫回原本的環境
  syncCurrentEnvUi();
  vizReplay.latestRaw = null;
  loadVizEvents([], 'idle');
  $('btn-replay-report-run').disabled = true;
  analyzeResult = null;
  selectedFuncIdx = 0;
  lockedSourceCode = null;
  currentEnvVersions = [];
  closeNotebook();
  updateNotebookCounts();
  $('report-content').innerHTML = '';
  switchCodeTab('edit');
  $('step1-func-picker').classList.add('hidden');
  lockedHighlightRange = null;
  $('func-highlight-locked').innerHTML = '';
  $('func-slots-locked').innerHTML = ''; $('func-gutter-locked').innerHTML = '';
  if (ws) { ws.close(); ws = null; }
  $('pbar').classList.add('indeterminate');
  $('pbar').style.width = '0%';
  $('import-upload-filename').textContent = '';
  clearPendingImport();
}

function resetAll() {
  resetWorkspaceState();
  goToStep(1);
  toggleImportPopover(false);
  showTestEntryScreen();
}

// 新增程式碼：全新空白頁（空程式碼、無測試對象、無需求/參數、未綁定任何環境）
function startBlankCode() {
  if (currentStep === 4 || currentStep === 4.5) {
    alert('測試生成進行中，請等它完成或取消後再新增程式碼');
    return;
  }
  resetWorkspaceState();
  // 需求與參數也清空，避免沿用上一個環境的設定
  $('domain-context').value = '';
  parsedRequirements = [];
  requirementAmbiguities = [];
  renderParsedRequirements();
  $('param-table').querySelector('tbody').innerHTML = '';
  $('versions-timeline').innerHTML = '<div class="report-hint" style="margin:0;">建立環境並執行第一次測試後，這裡會顯示程式碼的版本歷程。</div>';
  $('versions-diff-area').innerHTML = '';
  $('report-run-picker').innerHTML = '';
  $('coverage-trend-chart').innerHTML = '';
  $('report-content').innerHTML = '<div class="report-hint" style="margin:0;">建立環境並執行第一次測試後，這裡會顯示測試報告。</div>';
  draftAnalysis = null;
  sourceLabel = null;
  setSourceCode('');
  setCodeAnalyzeStatus('');
  goToStep(1);
  toggleImportPopover(false);
  $('source-code').focus();
}
$('btn-new-source').onclick = startBlankCode;

function statusBadge(status) {
  const label = { queued: '排隊中', running: '執行中', succeeded: '已完成', failed: '失敗', cancelled: '已取消' }[status] || status;
  return `<span class="status-badge status-${status}">${label}</span>`;
}

function fmtTime(iso) {
  if (!iso) return '—';
  const d = new Date(iso);
  return d.toLocaleString('zh-TW', { hour12: false });
}

let codeSlideEnvironmentCache = null;

// 目前環境：抽屜裡那片玻片泛紅；儲存按鈕說明「存回目前環境」或「存成新環境」
function syncCurrentEnvUi() {
  document.querySelectorAll('.code-slide-card').forEach((card) => {
    card.classList.toggle('is-current', currentEnvId != null && card.dataset.envId === String(currentEnvId));
  });
  const label = currentEnvId != null ? '儲存到目前環境（新增一筆版本紀錄）' : '儲存為新環境';
  $('btn-save-source').title = label;
  $('btn-save-source').setAttribute('aria-label', label);
}

function codeSlideEnvironmentCard(env, index) {
  // 卡片是可聚焦的 div（裡面要放刪除按鈕，button 不能巢狀）
  const title = env.func_name || env.name || '未命名程式';
  return `
    <div role="button" tabindex="0" class="code-slide-card${env.id === currentEnvId ? ' is-current' : ''}" data-env-id="${escapeHtml(String(env.id))}" data-env-name="${escapeHtml(env.name || '未命名程式')}" data-slide-index="${String(index + 1).padStart(2, '0')}" aria-label="開啟 ${escapeHtml(env.name || '未命名程式')}" style="--slide-order:${index}">
      <span class="code-slide-card-function">${escapeHtml(title)}</span>
      <span class="code-slide-card-meta"><span class="code-slide-card-current">目前環境 · </span>${env.func_name ? '' : '未選函式 · '}${escapeHtml(fmtTime(env.updated_at))}</span>
      <button type="button" class="code-slide-delete" aria-label="刪除 ${escapeHtml(env.name || '未命名程式')}" title="刪除這個環境（連同版本與執行紀錄）">
        <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="3 6 5 6 21 6"/><path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/><path d="M10 11v6"/><path d="M14 11v6"/><path d="M9 6V4a1 1 0 0 1 1-1h4a1 1 0 0 1 1 1v2"/></svg>
        <span class="code-slide-delete-confirm">確定刪除？</span>
      </button>
      <span class="code-slide-glass-edge" aria-hidden="true"></span>
    </div>`;
}

// 刪除環境：第一下變成「確定刪除？」，3 秒內再按一下才真的刪
async function deleteEnvironmentFromCard(card, btn) {
  if (!btn.classList.contains('is-confirm')) {
    btn.classList.add('is-confirm');
    clearTimeout(btn._resetTimer);
    btn._resetTimer = setTimeout(() => btn.classList.remove('is-confirm'), 3000);
    return;
  }
  clearTimeout(btn._resetTimer);
  btn.disabled = true;
  const envId = card.dataset.envId;
  const meta = card.querySelector('.code-slide-card-meta');
  try {
    const resp = await fetch(appUrl(`/api/environments/${envId}`), { method: 'DELETE', headers: csrfHeaders() });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.detail || '刪除失敗');
    if (String(currentEnvId) === envId) {
      // 刪掉的是目前環境：整頁清空（程式碼、需求、參數、版本、報告），回到全新空白頁
      startBlankCode();
    }
    codeSlideEnvironmentCache = null;
    renderCodeSlideDrawer();
  } catch (err) {
    btn.disabled = false;
    btn.classList.remove('is-confirm');
    meta.textContent = err.message;
    card.classList.add('has-error');
  }
}

async function renderCodeSlideDrawer() {
  const list = $('code-slide-list');
  list.innerHTML = '<div class="code-slide-empty">載入中…</div>';

  try {
    if (!codeSlideEnvironmentCache) {
      const resp = await fetch(appUrl('/api/environments'));
      const environments = await resp.json();
      if (!resp.ok) throw new Error(environments.detail || '載入程式庫失敗');
      codeSlideEnvironmentCache = environments;
    }
    const environments = codeSlideEnvironmentCache.slice();
    if (!environments.length) {
      list.innerHTML = '<div class="code-slide-empty">目前沒有已儲存的程式</div>';
      return;
    }
    list.innerHTML = environments.map(codeSlideEnvironmentCard).join('');
    syncCurrentEnvUi();
    list.querySelectorAll('[data-env-id]').forEach((card) => {
      const del = card.querySelector('.code-slide-delete');
      del.onclick = (e) => { e.stopPropagation(); deleteEnvironmentFromCard(card, del); };
      del.onkeydown = (e) => e.stopPropagation();
      card.onclick = () => openEnvironment(card.dataset.envId);
      card.onkeydown = (e) => {
        if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); openEnvironment(card.dataset.envId); }
      };
    });
  } catch (error) {
    list.innerHTML = `<div class="code-slide-empty">${escapeHtml(error.message)}</div>`;
  }
}

async function loadLibrary() {
  const tbody = $('library-table').querySelector('tbody');
  tbody.innerHTML = '<tr class="empty-row"><td colspan="6">載入中…</td></tr>';
  try {
    const resp = await fetch(appUrl('/api/environments'));
    const envs = await resp.json();
    if (!resp.ok) throw new Error(envs.detail || '載入失敗');
    codeSlideEnvironmentCache = envs;
    renderLibraryTable(envs);
  } catch (err) {
    tbody.innerHTML = `<tr class="empty-row"><td colspan="6">${err.message}</td></tr>`;
  }
}

function renderLibraryTable(envs) {
  const tbody = $('library-table').querySelector('tbody');
  tbody.innerHTML = '';
  if (!envs.length) {
    tbody.innerHTML = '<tr class="empty-row"><td colspan="6">還沒有任何環境，點右上角建立一個</td></tr>';
    return;
  }
  envs.forEach((env) => {
    const tr = document.createElement('tr');
    const latest = env.latest_run;
    const runCell = latest
      ? `${statusBadge(latest.status)}${latest.coverage_pct != null ? ` ${latest.coverage_pct}%` : ''}`
      : '<span class="hint" style="margin:0;">尚未執行</span>';
    tr.innerHTML = `
      <td><code>${escapeHtml(env.name)}</code></td>
      <td>${escapeHtml(env.func_name)}</td>
      <td>${escapeHtml(env.language)}</td>
      <td>${runCell}</td>
      <td>${fmtTime(env.updated_at)}</td>
      <td>
        <button type="button" class="btn btn-ghost btn-open-env">開啟</button>
        <button type="button" class="btn btn-ghost btn-delete-env">刪除</button>
      </td>
    `;
    tr.querySelector('.btn-open-env').onclick = () => openEnvironment(env.id);
    tr.querySelector('.btn-delete-env').onclick = async () => {
      if (!confirm(`確定要刪除環境「${env.name}」嗎？這會一併刪除它的版本與執行紀錄。`)) return;
      await fetch(appUrl(`/api/environments/${env.id}`), {
        method: 'DELETE', headers: csrfHeaders(),
      });
      loadLibrary();
    };
    tbody.appendChild(tr);
  });
}

$('btn-new-environment').onclick = () => {
  switchPage('test');
  resetAll();
  enterTestFlow();
};

const selectedTestType = 'mcdc';

function showEntryRightTopView(view) {
  const grid = $('entry-source-grid');
  const picker = $('env-picker');
  const showEl = view === 'picker' ? picker : grid;
  const hideEl = view === 'picker' ? grid : picker;
  hideEl.classList.add('hidden');
  showEl.classList.remove('hidden');
  showEl.classList.remove('entry-swap-anim');
  void showEl.offsetWidth;
  showEl.classList.add('entry-swap-anim');
  $('entry-right-top-title').textContent = view === 'picker' ? '選擇環境' : '程式碼來源';
}

function setLandingCamera(target) {
  const screen = $('test-entry-screen');
  screen.classList.remove('camera-overview', 'camera-desk', 'camera-cabinet', 'camera-computer');
  screen.classList.add(`camera-${target}`);
  if (target !== 'overview') {
    cancelAnimationFrame(landingParallaxFrame);
    setLandingParallax();
  }
}

let landingCameraHoverEnabled = false;
function showTestEntryScreen() {
  $('test-entry-screen').classList.remove('hidden');
  $('test-layout').classList.add('hidden');
  $('app-content').classList.add('landing-active');
  landingCameraHoverEnabled = false;
  resetLandingHomeState();
}

const landingScreen = $('test-entry-screen');
let landingParallaxFrame = 0;
const LANDING_VIEW_STATES = new Set([
  'home',
  'library',
  'test-entering',
  'test',
  'settings-entering',
  'settings',
]);
let landingViewState = 'home';

function setLandingViewState(nextState) {
  if (!LANDING_VIEW_STATES.has(nextState)) return;
  if (nextState !== 'home') closeAllAccountPanels();
  landingViewState = nextState;
  landingScreen.dataset.landingState = nextState;
}

setLandingViewState('home');

function syncLandingBrandWidth() {
  const brandText = landingScreen.querySelector('.lab-scene-title-brand-text');
  const targetText = landingScreen.querySelector('.lab-scene-title-kicker > span:first-child');
  if (!brandText || !targetText) return;
  brandText.style.transform = 'none';
  const naturalWidth = brandText.getBoundingClientRect().width;
  const targetWidth = targetText.getBoundingClientRect().width;
  if (naturalWidth > 0 && targetWidth > 0) {
    brandText.style.transform = `scaleX(${targetWidth / naturalWidth})`;
  }
}
const LANDING_SCRAMBLE_POOLS = {
  latin:'ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789<>/{}[]',
  cjk:'神經符號交織網布林導數測試模型安全合規',
};
let landingTitleIntroPlayed = false;

function randomScrambleChar(poolName) {
  const pool = LANDING_SCRAMBLE_POOLS[poolName] || LANDING_SCRAMBLE_POOLS.latin;
  return pool[Math.floor(Math.random() * pool.length)];
}

function setLandingScrambleFinal() {
  landingScreen.querySelectorAll('.scramble-target').forEach((element) => {
    element.textContent = element.dataset.final || '';
  });
}

function prepareLandingTitleScramble() {
  landingScreen.querySelectorAll('.scramble-target').forEach((element) => {
    const finalText = element.dataset.final || '';
    const poolName = element.dataset.scramblePool;
    element.textContent = [...finalText].map((char) => /\s/.test(char) ? char : randomScrambleChar(poolName)).join('');
  });
}

function scrambleLandingElement(element, duration = 650) {
  return new Promise((resolve) => {
    const finalChars = [...(element.dataset.final || '')];
    const poolName = element.dataset.scramblePool;
    let startedAt = 0;
    let lastSwapAt = 0;
    const lockStep = duration / Math.max(1, finalChars.length);

    function frame(now) {
      if (!startedAt) startedAt = now;

      const elapsed = now - startedAt;
      const lockedCount = Math.min(finalChars.length, Math.floor(elapsed / lockStep));
      if (now - lastSwapAt >= 42 || lockedCount === finalChars.length) {
        element.textContent = finalChars.map((char, index) => {
          if (/\s/.test(char) || index < lockedCount) return char;
          return randomScrambleChar(poolName);
        }).join('');
        lastSwapAt = now;
      }

      if (lockedCount < finalChars.length) {
        requestAnimationFrame(frame);
      } else {
        element.textContent = finalChars.join('');
        resolve();
      }
    }
    requestAnimationFrame(frame);
  });
}

const landingFlickerTimers = new Set();
let landingRandomFlickerActive = false;

function queueManagedTimeout(timerSet, callback, delay) {
  const timer = setTimeout(() => {
    timerSet.delete(timer);
    callback();
  }, delay);
  timerSet.add(timer);
  return timer;
}

function stopLandingRandomFlicker() {
  landingRandomFlickerActive = false;
  landingFlickerTimers.forEach((timer) => clearTimeout(timer));
  landingFlickerTimers.clear();
  landingScreen.querySelectorAll('.landing-glitch-hidden').forEach((element) => {
    element.classList.remove('landing-glitch-hidden');
  });
}

function runLandingFlickerGroup(elements, visibleMin = 100, visibleMax = 3000, firstDelayMax = null) {
  if (!landingRandomFlickerActive || !elements.length) return;
  const visibleDuration = firstDelayMax == null
    ? visibleMin + Math.random() * (visibleMax - visibleMin)
    : Math.random() * firstDelayMax;
  queueManagedTimeout(landingFlickerTimers, () => {
    if (!landingRandomFlickerActive) return;
    elements.forEach((element) => element.classList.add('landing-glitch-hidden'));
    const hiddenDuration = 100 + Math.random() * 58;
    queueManagedTimeout(landingFlickerTimers, () => {
      elements.forEach((element) => element.classList.remove('landing-glitch-hidden'));
      runLandingFlickerGroup(elements, visibleMin, visibleMax);
    }, hiddenDuration);
  }, visibleDuration);
}

function startLandingRandomFlicker() {
  stopLandingRandomFlicker();
  landingRandomFlickerActive = true;
  const selectorGroups = [
    { selectors:['.lab-layer-cabinet', '.lab-reflection-cabinet'] },
    { selectors:['.lab-layer-workbench', '.lab-reflection-workbench'] },
    { selectors:['.lab-layer-computer', '.lab-reflection-computer'] },
    { selectors:['.lab-layer-foreground-left', '.lab-layer-foreground-left-halftone'], visibleMin:500, visibleMax:750, firstDelayMax:120 },
    { selectors:['.lab-layer-foreground-right'], visibleMin:300, visibleMax:450, firstDelayMax:120 },
  ];
  selectorGroups.forEach(({ selectors, visibleMin, visibleMax, firstDelayMax }) => {
    const elements = [...landingScreen.querySelectorAll(selectors.join(','))];
    runLandingFlickerGroup(elements, visibleMin, visibleMax, firstDelayMax);
  });
}

const landingIdleGlitchTimers = new Set();
let landingIdleGlitchStarted = false;

function scheduleLandingIdleGlitch(elements, isFirstRun = false) {
  const group = Array.isArray(elements) ? elements.filter(Boolean) : [elements].filter(Boolean);
  if (!group.length) return;
  const delay = isFirstRun
    ? 9000 + Math.random() * 30000
    : 10000 + Math.random() * 42000;
  queueManagedTimeout(landingIdleGlitchTimers, () => {
    const landingIsIdle = !landingScreen.classList.contains('hidden')
      && landingScreen.classList.contains('camera-overview')
      && !landingScreen.classList.contains('title-decoding');
    if (landingIsIdle) {
      group.forEach((element) => element.classList.add('landing-idle-glitch'));
      const glitchDuration = 110 + Math.random() * 170;
      queueManagedTimeout(landingIdleGlitchTimers, () => {
        group.forEach((element) => element.classList.remove('landing-idle-glitch'));
        scheduleLandingIdleGlitch(group);
      }, glitchDuration);
    } else {
      group.forEach((element) => element.classList.remove('landing-idle-glitch'));
      scheduleLandingIdleGlitch(group);
    }
  }, delay);
}

function startLandingIdleGlitches() {
  if (landingIdleGlitchStarted || matchMedia('(prefers-reduced-motion: reduce)').matches) return;
  landingIdleGlitchStarted = true;
  [
    [landingScreen.querySelector('.lab-layer-cabinet')],
    [landingScreen.querySelector('.lab-layer-workbench')],
    [landingScreen.querySelector('.lab-layer-computer')],
    [
      landingScreen.querySelector('.lab-light-on-hanging-display'),
      landingScreen.querySelector('.lab-light-off-hanging-display'),
      landingScreen.querySelector('.lab-hanging-display-copy'),
    ],
    [
      landingScreen.querySelector('.lab-layer-foreground-left'),
      landingScreen.querySelector('.lab-layer-foreground-left-halftone'),
    ],
    [landingScreen.querySelector('.lab-layer-foreground-right')],
  ].forEach((group) => scheduleLandingIdleGlitch(group, true));
}

const landingLightFlickerTimers = new Set();
let landingLightFlickerStarted = false;

function scheduleLandingLightFlicker(lightGroup, isFirstRun = false) {
  const delay = isFirstRun
    ? 1200 + Math.random() * 2600
    : 3800 + Math.random() * 5200;
  queueManagedTimeout(landingLightFlickerTimers, () => {
    const landingIsIdle = !landingScreen.classList.contains('hidden')
      && landingScreen.classList.contains('camera-overview')
      && !landingScreen.classList.contains('title-decoding');
    if (!landingIsIdle) {
      landingScreen.classList.remove(`${lightGroup}-lights-off`);
      scheduleLandingLightFlicker(lightGroup);
      return;
    }
    const offClass = `${lightGroup}-lights-off`;
    const pulseCount = 2 + Math.floor(Math.random() * 2);
    const pulse = (index) => {
      landingScreen.classList.add(offClass);
      queueManagedTimeout(landingLightFlickerTimers, () => {
        landingScreen.classList.remove(offClass);
        if (index + 1 < pulseCount) {
          queueManagedTimeout(landingLightFlickerTimers, () => pulse(index + 1), 100 + Math.random() * 140);
        } else {
          scheduleLandingLightFlicker(lightGroup);
        }
      }, 90 + Math.random() * 130);
    };
    pulse(0);
  }, delay);
}

function startLandingLightFlickers() {
  if (landingLightFlickerStarted || matchMedia('(prefers-reduced-motion: reduce)').matches) return;
  landingLightFlickerStarted = true;
  ['cabinet', 'computer'].forEach((lightGroup) => scheduleLandingLightFlicker(lightGroup, true));
}

let landingRoomLightTimer = 0;
let landingRoomLightSwitchingStarted = false;

function startLandingRoomDistortion() {
  landingScreen.classList.remove('room-camera-returning');
  landingScreen.classList.add('room-power-distortion', 'room-camera-zoomed');
}

function stopLandingRoomDistortion() {
  landingScreen.classList.remove('room-power-distortion', 'room-camera-zoomed');
}

function returnLandingRoomCamera() {
  landingScreen.classList.remove('room-camera-zoomed');
  landingScreen.classList.add('room-camera-returning');
}

function scheduleLandingRoomLightSwitch() {
  clearTimeout(landingRoomLightTimer);
  const delay = 7000 + Math.random() * 23000;
  landingRoomLightTimer = setTimeout(() => {
    if (landingScreen.classList.contains('hidden')) {
      landingScreen.classList.remove('room-lights-off', 'room-lights-switching', 'room-camera-returning');
      stopLandingRoomDistortion();
      scheduleLandingRoomLightSwitch();
      return;
    }
    landingScreen.classList.add('room-lights-switching');
    const sequence = [
      [true, 90],
      [false, 90],
      [true, 3000],
      [false, 100],
      [true, 90],
      [false, 100],
      [true, 90],
      [false, 80],
    ];
    const runStep = (index) => {
      if (index >= sequence.length) {
        landingScreen.classList.remove('room-lights-off', 'room-lights-switching', 'room-camera-returning');
        stopLandingRoomDistortion();
        scheduleLandingRoomLightSwitch();
        return;
      }
      if (index === 3) returnLandingRoomCamera();
      if (index === 5) stopLandingRoomDistortion();
      if (index === 6) landingScreen.classList.remove('room-camera-returning');
      const [lightsOff, duration] = sequence[index];
      landingScreen.classList.toggle('room-lights-off', lightsOff);
      if (index === 2) requestAnimationFrame(startLandingRoomDistortion);
      landingRoomLightTimer = setTimeout(() => runStep(index + 1), duration);
    };
    runStep(0);
  }, delay);
}

function startLandingRoomLightSwitching() {
  if (landingRoomLightSwitchingStarted || matchMedia('(prefers-reduced-motion: reduce)').matches) return;
  landingRoomLightSwitchingStarted = true;
  scheduleLandingRoomLightSwitch();
}

const landingHoverLightTimers = new Set();
let landingHoverLightGroup = null;

function stopLandingHoverLightFlicker() {
  landingHoverLightGroup = null;
  landingHoverLightTimers.forEach((timer) => clearTimeout(timer));
  landingHoverLightTimers.clear();
  landingScreen.classList.remove('cabinet-lights-off', 'computer-lights-off');
}

function scheduleLandingHoverLightFlicker(lightGroup) {
  if (landingHoverLightGroup !== lightGroup) return;
  const delay = 100 + Math.random() * 18000;
  queueManagedTimeout(landingHoverLightTimers, () => {
    if (landingHoverLightGroup !== lightGroup || landingScreen.classList.contains('title-decoding')) {
      scheduleLandingHoverLightFlicker(lightGroup);
      return;
    }
    const offClass = `${lightGroup}-lights-off`;
    const pulseCount = 2 + Math.floor(Math.random() * 3);
    const pulse = (index) => {
      if (landingHoverLightGroup !== lightGroup) return;
      landingScreen.classList.add(offClass);
      queueManagedTimeout(landingHoverLightTimers, () => {
        landingScreen.classList.remove(offClass);
        if (landingHoverLightGroup !== lightGroup) return;
        if (index + 1 < pulseCount) {
          queueManagedTimeout(landingHoverLightTimers, () => pulse(index + 1), 100 + Math.random() * 140);
        } else {
          scheduleLandingHoverLightFlicker(lightGroup);
        }
      }, 90 + Math.random() * 130);
    };
    pulse(0);
  }, delay);
}

function startLandingHoverLightFlicker(cameraTarget) {
  const lightGroup = cameraTarget === 'cabinet' || cameraTarget === 'computer' ? cameraTarget : null;
  stopLandingHoverLightFlicker();
  if (!lightGroup || matchMedia('(prefers-reduced-motion: reduce)').matches) return;
  landingHoverLightGroup = lightGroup;
  scheduleLandingHoverLightFlicker(lightGroup);
}

function waitForLandingSubtitleReveal(title) {
  if (matchMedia('(prefers-reduced-motion: reduce)').matches) return Promise.resolve();
  const subtitle = title.querySelector('.lab-scene-title-sub');
  if (!subtitle) return Promise.resolve();
  return new Promise((resolve) => {
    const finish = () => {
      subtitle.removeEventListener('transitionend', handleTransitionEnd);
      resolve();
    };
    const fallback = setTimeout(finish, 800);
    const handleTransitionEnd = (event) => {
      if (event.propertyName !== 'clip-path') return;
      clearTimeout(fallback);
      finish();
    };
    subtitle.addEventListener('transitionend', handleTransitionEnd);
  });
}

async function playLandingTitleIntro() {
  const title = landingScreen.querySelector('.lab-scene-title');
  if (!title) return;
  if (landingTitleIntroPlayed || matchMedia('(prefers-reduced-motion: reduce)').matches) {
    setLandingScrambleFinal();
    stopLandingRandomFlicker();
    landingScreen.classList.remove('title-decoding');
    landingScreen.classList.add('intro-shade-fading', 'intro-shade-cleared');
    title.classList.add('title-intro-complete');
    startLandingIdleGlitches();
    startLandingLightFlickers();
    startLandingRoomLightSwitching();
    return;
  }

  landingTitleIntroPlayed = true;
  landingScreen.classList.remove('intro-shade-cleared');
  void landingScreen.querySelector('.lab-entry-shade')?.offsetWidth;
  landingScreen.classList.add('intro-shade-fading');
  landingScreen.classList.add('title-decoding');
  startLandingRandomFlicker();
  title.classList.add('title-scrambling');
  prepareLandingTitleScramble();
  const brand = title.querySelector('.lab-scene-title-brand-text');
  const nsn = title.querySelector('.lab-scene-title-nsn-text');
  const kickerLines = [...title.querySelectorAll('.lab-scene-title-kicker .scramble-target')];
  await Promise.all([
    scrambleLandingElement(brand, 650),
    scrambleLandingElement(nsn, 650),
    scrambleLandingElement(kickerLines[0], 650),
    scrambleLandingElement(kickerLines[1], 650),
  ]);
  syncLandingBrandWidth();
  title.classList.remove('title-scrambling');
  title.classList.add('title-intro-complete');
  await waitForLandingSubtitleReveal(title);
  stopLandingRandomFlicker();
  landingScreen.classList.remove('title-decoding');
  landingScreen.classList.add('intro-shade-cleared');
  startLandingIdleGlitches();
  startLandingLightFlickers();
  startLandingRoomLightSwitching();
}
if (document.fonts?.ready) {
  document.fonts.ready.then(() => requestAnimationFrame(syncLandingBrandWidth));
} else {
  requestAnimationFrame(syncLandingBrandWidth);
}
window.addEventListener('resize', syncLandingBrandWidth);

async function revealLandingSceneWhenReady() {
  const images = [...landingScreen.querySelectorAll('.lab-stage img')];
  await Promise.allSettled(images.map((image) => {
    if (image.complete) {
      return image.naturalWidth && typeof image.decode === 'function' ? image.decode() : Promise.resolve();
    }
    return new Promise((resolve) => {
      image.addEventListener('load', resolve, { once:true });
      image.addEventListener('error', resolve, { once:true });
    });
  }));
  if (document.fonts?.ready) await document.fonts.ready;
  syncLandingBrandWidth();
  setLandingCamera('overview');
  requestAnimationFrame(() => {
    landingScreen.classList.add('scene-ready');
    playLandingTitleIntro();
  });
}
revealLandingSceneWhenReady();

function setLandingParallax(nx = 0, ny = 0) {
  landingScreen.style.setProperty('--p-bg-x', `${(-nx * .1875).toFixed(4)}rem`);
  landingScreen.style.setProperty('--p-bg-y', `${(-ny * .125).toFixed(4)}rem`);
  landingScreen.style.setProperty('--p-mid-x', `${(-nx * .5).toFixed(4)}rem`);
  landingScreen.style.setProperty('--p-mid-y', `${(-ny * .3125).toFixed(4)}rem`);
  landingScreen.style.setProperty('--p-front-x', `${(-nx).toFixed(4)}rem`);
  landingScreen.style.setProperty('--p-front-y', `${(-ny * .625).toFixed(4)}rem`);
  landingScreen.style.setProperty('--p-display-x', `${(-nx * 1.35).toFixed(4)}rem`);
  landingScreen.style.setProperty('--p-display-y', `${(-ny * .84375).toFixed(4)}rem`);
}
landingScreen.addEventListener('pointermove', (event) => {
  if (event.movementX || event.movementY) {
    landingCameraHoverEnabled = true;
    const destination = event.target.closest?.('.lab-destination-btn');
    if (destination) setLandingCamera(destination.dataset.camera);
  }
  if (matchMedia('(prefers-reduced-motion: reduce)').matches) return;
  if (!landingScreen.classList.contains('camera-overview')) {
    cancelAnimationFrame(landingParallaxFrame);
    setLandingParallax();
    return;
  }
  const rect = landingScreen.getBoundingClientRect();
  const nx = ((event.clientX - rect.left) / rect.width - .5) * 2;
  const ny = ((event.clientY - rect.top) / rect.height - .5) * 2;
  cancelAnimationFrame(landingParallaxFrame);
  landingParallaxFrame = requestAnimationFrame(() => setLandingParallax(nx, ny));
});
landingScreen.addEventListener('pointerleave', () => setLandingParallax());

const landingDestinationNav = landingScreen.querySelector('.lab-destination-nav');
const landingDestinationNavHome = document.createComment('landing-destination-nav-home');
landingDestinationNav.before(landingDestinationNavHome);
const landingDestinationCube = $('landing-destination-cube');
const landingDestinationPreviewHome = $('landing-destination-preview-home');
const landingLibraryPortal = $('landing-library-portal');
const landingLibraryList = $('landing-library-list');
let landingLibraryEntryActive = false;
let landingLibraryCloseTimer = 0;
let landingLibraryScrollFrame = 0;
let landingLibraryOpenSequence = 0;
let landingDestinationArcResetTimer = 0;
let landingDestinationCompact = false;
let landingDestinationCommittedCamera = 'overview';
let landingDestinationPreviewOpen = false;

function showTestDestinationNav() {
  landingDestinationNav.classList.remove('is-settings-overlay');
  landingDestinationNav.classList.add('is-test-overlay');
  $('page-test').append(landingDestinationNav);
  landingDestinationCommittedCamera = 'desk';
  landingDestinationPreviewOpen = false;
  collapseLandingDestinationNav();
}

function resetLandingHomeState() {
  closeLandingLibraryPortal();
  landingDestinationNav.classList.remove('is-test-overlay');
  if (landingComputerScreenPortal.classList.contains('is-settings-open')) {
    closeLandingComputerSettings();
  } else {
    landingDestinationNav.classList.remove('is-settings-overlay');
    landingDestinationNavHome.after(landingDestinationNav);
  }
  landingDestinationCompact = false;
  landingDestinationCommittedCamera = 'overview';
  landingDestinationPreviewOpen = false;
  clearTimeout(landingDestinationArcResetTimer);
  delete landingDestinationNav.dataset.arcTarget;
  landingDestinationNav.classList.remove('is-collapsed', 'is-previewing');
  landingScreen.classList.remove('camera-microscope-entering');
  landingScreen.querySelectorAll('.lab-destination-btn').forEach((button) => {
    button.blur();
    button.removeAttribute('aria-busy');
  });
  stopLandingHoverLightFlicker();
  setLandingViewState('home');
  setLandingCamera('overview');
}

function collapseLandingDestinationNav() {
  landingDestinationCompact = true;
  clearTimeout(landingDestinationArcResetTimer);
  delete landingDestinationNav.dataset.arcTarget;
  landingDestinationNav.classList.remove('is-previewing');
  landingDestinationNav.classList.add('is-collapsed');
}

function expandLandingDestinationNav() {
  landingDestinationNav.classList.remove('is-collapsed');
  landingDestinationNav.classList.add('is-previewing');
}

document.querySelectorAll('.lab-destination-btn').forEach((button) => {
  button.addEventListener('click', (event) => {
    if (landingDestinationNav.classList.contains('is-test-overlay')) {
      if (button.dataset.camera === 'desk') {
        collapseLandingDestinationNav();
        event.stopImmediatePropagation();
        return;
      }
      goToTestHome();
      // 首頁剛從隱藏狀態顯示：先無動畫地把鏡頭定在全景，之後切換目的地才會有平移動畫
      const stage = landingScreen.querySelector('.lab-stage');
      stage.style.transition = 'none';
      setLandingCamera('overview');
      void stage.offsetWidth;
      stage.style.transition = '';
      void stage.offsetWidth;
    }
    if (landingViewState === 'settings') {
      closeLandingComputerSettings();
      if (button.dataset.camera === 'computer') {
        landingDestinationCommittedCamera = 'computer';
        landingDestinationPreviewOpen = false;
        collapseLandingDestinationNav();
        stopLandingHoverLightFlicker();
        setLandingCamera('overview');
        event.stopImmediatePropagation();
        return;
      }
    }
    landingDestinationCommittedCamera = button.dataset.camera;
    landingDestinationPreviewOpen = false;
    collapseLandingDestinationNav();
  });
  button.addEventListener('pointerenter', () => {
    if (button.dataset.camera !== 'cabinet' && landingLibraryEntryActive) {
      closeLandingLibraryPortal();
    }
    clearTimeout(landingDestinationArcResetTimer);
    landingDestinationNav.dataset.arcTarget = button.dataset.camera;
    const settingsAreOpen = landingComputerScreenPortal.classList.contains('is-settings-open');
    if (landingCameraHoverEnabled && !settingsAreOpen) setLandingCamera(button.dataset.camera);
    startLandingHoverLightFlicker(button.dataset.camera);
  });
  button.addEventListener('focus', () => {
    if (button.dataset.camera !== 'cabinet' && landingLibraryEntryActive) {
      closeLandingLibraryPortal();
    }
    clearTimeout(landingDestinationArcResetTimer);
    landingDestinationNav.dataset.arcTarget = button.dataset.camera;
  });
  button.addEventListener('pointerleave', () => {
    stopLandingHoverLightFlicker();
    clearTimeout(landingDestinationArcResetTimer);
    landingDestinationArcResetTimer = setTimeout(() => {
      delete landingDestinationNav.dataset.arcTarget;
    }, 280);
    if (
      landingComputerEntryActive
      || landingLibraryEntryActive
      || landingComputerScreenPortal.classList.contains('is-settings-open')
      || landingViewState === 'test-entering'
    ) return;
    setLandingCamera('overview');
  });
});
const isImportReturnCube = () => $('test-layout').classList.contains('is-importing')
  && landingDestinationNav.classList.contains('is-test-overlay');
landingDestinationCube.addEventListener('pointerenter', () => {
  if (isImportReturnCube()) return;
  landingDestinationPreviewOpen = true;
  expandLandingDestinationNav();
});
landingDestinationCube.addEventListener('click', () => {
  if (isImportReturnCube()) { toggleImportPopover(false); return; }
  landingDestinationPreviewOpen = true;
  expandLandingDestinationNav();
});
landingDestinationCube.addEventListener('focus', () => {
  if (isImportReturnCube()) return;
  landingDestinationPreviewOpen = true;
  expandLandingDestinationNav();
  $('btn-lab-library').focus();
});
landingDestinationPreviewHome.addEventListener('click', () => {
  if (landingDestinationNav.classList.contains('is-test-overlay')) goToTestHome();
  else resetLandingHomeState();
});
landingDestinationNav.addEventListener('pointerleave', () => {
  if (!landingDestinationCompact) return;
  landingDestinationNav.classList.remove('is-previewing');
  landingDestinationNav.classList.add('is-collapsed');
  if (landingDestinationPreviewOpen && landingDestinationCommittedCamera === 'cabinet' && !landingLibraryEntryActive) {
    openLandingLibraryPortal();
  }
  landingDestinationPreviewOpen = false;
});
landingDestinationNav.addEventListener('focusout', () => {
  requestAnimationFrame(() => {
    if (!landingDestinationNav.contains(document.activeElement)) delete landingDestinationNav.dataset.arcTarget;
  });
});
window.addEventListener('pageshow', () => {
  landingCameraHoverEnabled = false;
  resetLandingHomeState();
});
function formatLandingLibraryRun(latestRun) {
  if (!latestRun) return '—';
  if (latestRun.status === 'queued') return '等待中';
  if (latestRun.status === 'running') return '執行中';
  if (latestRun.status === 'failed') return '失敗';
  if (latestRun.status === 'cancelled') return '已取消';
  return latestRun.finished_at ? fmtTime(latestRun.finished_at) : '完成';
}

function renderLandingLibrary(envs) {
  landingLibraryList.replaceChildren();
  if (!envs.length) {
    const empty = document.createElement('div');
    empty.className = 'lab-library-empty';
    empty.textContent = '尚未建立程式庫';
    landingLibraryList.appendChild(empty);
    playLandingLibraryEntrance();
    return;
  }
  envs.forEach((env) => {
    const latestRun = env.latest_run;
    const runText = formatLandingLibraryRun(latestRun);
    const coverageText = latestRun?.coverage_pct == null ? '—' : `${latestRun.coverage_pct}%`;
    const row = document.createElement('button');
    row.type = 'button';
    row.className = 'lab-library-row';
    row.dataset.environmentId = env.id;
    row.innerHTML = `<span class="lab-library-meta"><span class="lab-library-name">${escapeHtml(env.name)}</span><span class="lab-library-run${runText === '—' ? ' lab-library-value-empty' : ''}">${escapeHtml(runText)}</span></span><span class="lab-library-coverage${coverageText === '—' ? ' lab-library-value-empty' : ''}">${coverageText}</span>`;
    row.onclick = async () => {
      if (!row.classList.contains('is-selected')) {
        selectLandingLibraryRow(row, true);
        return;
      }
      closeLandingLibraryPortal();
      await playLandingTestTransition(1050);
      await openEnvironment(env.id);
    };
    landingLibraryList.appendChild(row);
  });
  const initialRow = [...landingLibraryList.querySelectorAll('.lab-library-row')]
    .find((row) => row.dataset.environmentId === currentEnvId)
    || landingLibraryList.querySelector('.lab-library-row');
  if (initialRow) selectLandingLibraryRow(initialRow);
  requestAnimationFrame(playLandingLibraryEntrance);
}

function playLandingLibraryEntrance() {
  landingLibraryPortal.classList.remove('is-populating');
  void landingLibraryPortal.offsetWidth;
  landingLibraryPortal.classList.add('is-populating');
}

function selectLandingLibraryRow(row, smooth = false) {
  if (!row) return;
  updateLandingLibraryRowDepth(row);
  const targetTop = row.offsetTop - (landingLibraryList.clientHeight - row.offsetHeight) / 2;
  landingLibraryList.scrollTo({ top:targetTop, behavior:smooth ? 'smooth' : 'auto' });
}

function updateLandingLibraryRowDepth(selectedRow) {
  const rows = [...landingLibraryList.querySelectorAll('.lab-library-row')];
  const selectedIndex = rows.indexOf(selectedRow);
  const visibleStart = Math.max(0, selectedIndex - 2);
  rows.forEach((row, index) => {
    const distance = Math.abs(index - selectedIndex);
    row.style.setProperty('--library-row-index', Math.max(0, index - visibleStart));
    row.classList.toggle('is-selected', distance === 0);
    row.classList.toggle('is-distance-one', distance === 1);
    row.classList.toggle('is-distance-two', distance === 2);
    row.tabIndex = distance <= 2 ? 0 : -1;
  });
}

landingLibraryList.addEventListener('scroll', () => {
  cancelAnimationFrame(landingLibraryScrollFrame);
  landingLibraryScrollFrame = requestAnimationFrame(() => {
    const listRect = landingLibraryList.getBoundingClientRect();
    const center = listRect.top + listRect.height / 2;
    const rows = [...landingLibraryList.querySelectorAll('.lab-library-row')];
    const nearest = rows.reduce((selected, row) => {
      const rect = row.getBoundingClientRect();
      const distance = Math.abs(rect.top + rect.height / 2 - center);
      return !selected || distance < selected.distance ? { row, distance } : selected;
    }, null);
    if (nearest) updateLandingLibraryRowDepth(nearest.row);
  });
});

function positionLandingLibraryPortal() {
  const label = landingScreen.querySelector('[data-destination-label="cabinet"]');
  const screenRect = landingScreen.getBoundingClientRect();
  const labelRect = label.getBoundingClientRect();
  landingScreen.style.setProperty('--library-portal-x', `${labelRect.left - screenRect.left}px`);
  landingScreen.style.setProperty('--library-portal-y', `${labelRect.top - screenRect.top}px`);
}

async function openLandingLibraryPortal() {
  if (landingLibraryEntryActive) return;
  clearTimeout(landingLibraryCloseTimer);
  const openSequence = ++landingLibraryOpenSequence;
  const cameraAlreadyFocused = landingScreen.classList.contains('camera-cabinet');
  landingLibraryEntryActive = true;
  setLandingViewState('library');
  landingScreen.classList.add('library-portal-open');
  setLandingCamera('cabinet');
  await new Promise((resolve) => setTimeout(resolve, cameraAlreadyFocused ? 120 : 1060));
  if (!landingLibraryEntryActive || openSequence !== landingLibraryOpenSequence) return;
  positionLandingLibraryPortal();
  landingLibraryPortal.hidden = false;
  landingLibraryPortal.classList.add('is-open');
  landingLibraryPortal.setAttribute('aria-hidden', 'false');
  landingLibraryList.innerHTML = '<div class="lab-library-empty">讀取中</div>';
  try {
    const response = await fetch(appUrl('/api/environments'));
    const envs = await response.json();
    if (!response.ok) throw new Error(envs.detail || '程式庫讀取失敗');
    renderLandingLibrary(envs);
  } catch (error) {
    landingLibraryList.innerHTML = `<div class="lab-library-empty">${escapeHtml(error.message)}</div>`;
  }
}

function closeLandingLibraryPortal() {
  clearTimeout(landingLibraryCloseTimer);
  landingLibraryOpenSequence += 1;
  landingLibraryEntryActive = false;
  landingScreen.classList.remove('library-portal-open');
  landingLibraryPortal.classList.remove('is-open');
  landingLibraryPortal.setAttribute('aria-hidden', 'true');
  landingLibraryCloseTimer = setTimeout(() => {
    if (!landingLibraryEntryActive) landingLibraryPortal.hidden = true;
  }, 480);
}

$('btn-lab-library').onclick = () => {
  if (landingViewState === 'library' && landingLibraryEntryActive) {
    closeLandingLibraryPortal();
    setLandingViewState('home');
    setLandingCamera('overview');
    return;
  }
  openLandingLibraryPortal();
};
$('landing-library-create').onclick = () => {
  closeLandingLibraryPortal();
  $('btn-new-environment').click();
};
window.addEventListener('resize', () => {
  if (landingLibraryEntryActive) positionLandingLibraryPortal();
});
document.addEventListener('keydown', (event) => {
  if (event.key !== 'Escape' || !landingLibraryEntryActive) return;
  closeLandingLibraryPortal();
  setLandingViewState('home');
  setLandingCamera('overview');
});
const LANDING_TEST_TRANSITION_DURATION = 1750;

async function playLandingTestTransition(deskSettleDuration = 0) {
  const reduceMotion = matchMedia('(prefers-reduced-motion: reduce)').matches;
  setLandingViewState('test-entering');
  setLandingCamera('desk');
  if (!reduceMotion && deskSettleDuration) {
    await new Promise((resolve) => setTimeout(resolve, deskSettleDuration));
  }
  landingScreen.classList.add('camera-microscope-entering');
  if (!reduceMotion) {
    await new Promise((resolve) => setTimeout(resolve, LANDING_TEST_TRANSITION_DURATION));
  }
}

$('btn-lab-test').onclick = async () => {
  const button = $('btn-lab-test');
  if (landingViewState === 'test-entering' || button.hasAttribute('aria-busy')) return;
  closeLandingLibraryPortal();
  currentEnvId = null;
  syncCurrentEnvUi();
  button.setAttribute('aria-busy', 'true');
  await playLandingTestTransition();
  button.removeAttribute('aria-busy');
  enterTestFlow();
  await applyPendingAccountRepository();
};
let landingComputerEntryActive = false;
const LANDING_SCREEN_SOURCE_QUAD = [
  [739 / 1536, 344 / 1024],
  [1217 / 1536, 296 / 1024],
  [1200 / 1536, 599 / 1024],
  [708 / 1536, 597 / 1024],
];
const LANDING_SCREEN_ENTRY_DURATION = 1550;
const LANDING_SCREEN_ATTACH_DURATION = 850;
const LANDING_SCREEN_PHASE_OVERLAP = 0;
const LANDING_SETTINGS_ORB_DURATION = 900;
const landingComputerTransformProbe = landingScreen.querySelector('.lab-computer-transform-probe');
LANDING_SCREEN_SOURCE_QUAD.forEach(([x, y]) => {
  const point = document.createElement('i');
  point.style.left = `${x * 100}%`;
  point.style.top = `${y * 100}%`;
  landingComputerTransformProbe.append(point);
});
const landingComputerScreenPortal = document.createElement('div');
landingComputerScreenPortal.className = 'lab-computer-screen-portal';
landingComputerScreenPortal.setAttribute('aria-hidden', 'true');
const landingComputerScreenImage = document.createElement('img');
landingComputerScreenImage.className = 'lab-computer-screen-portal-image';
landingComputerScreenImage.src = 'assets/lab-layers-v1/31-computer-screen-front.png';
landingComputerScreenImage.alt = '';
const landingComputerSettingsHost = document.createElement('div');
landingComputerSettingsHost.className = 'lab-computer-screen-settings';
const landingComputerScreenTransition = document.createElement('div');
landingComputerScreenTransition.className = 'lab-computer-screen-transition';
landingComputerScreenPortal.append(
  landingComputerScreenImage,
  landingComputerSettingsHost,
  landingComputerScreenTransition,
);
document.body.append(landingComputerScreenPortal);
const landingSettingsPage = $('page-settings');
const landingSettingsPlaceholder = document.createComment('settings-page-home');
landingSettingsPage.parentNode.insertBefore(landingSettingsPlaceholder, landingSettingsPage);
let landingSettingsColorDistortionTimer = 0;
let landingSettingsColorDistortionBurstTimer = 0;
let landingSettingsColorWaveTimer = 0;
const landingSettingsWaveNoise = $('terminal-wave-noise');
const landingSettingsWaveMap = $('terminal-wave-map');

function updateLandingSettingsWave() {
  landingSettingsWaveNoise.setAttribute('seed', String(Math.floor(Math.random() * 997) + 1));
  landingSettingsWaveNoise.setAttribute(
    'baseFrequency',
    `${(.0005 + Math.random() * .0015).toFixed(4)} ${(.014 + Math.random() * .018).toFixed(4)}`,
  );
  landingSettingsWaveMap.setAttribute('scale', String(2.5 + Math.random() * 3.5));
}

function stopLandingSettingsColorDistortion() {
  clearTimeout(landingSettingsColorDistortionTimer);
  clearTimeout(landingSettingsColorDistortionBurstTimer);
  clearInterval(landingSettingsColorWaveTimer);
  landingSettingsColorDistortionTimer = 0;
  landingSettingsColorDistortionBurstTimer = 0;
  landingSettingsColorWaveTimer = 0;
  landingSettingsWaveMap.setAttribute('scale', '0');
  landingComputerSettingsHost.classList.remove('terminal-color-distortion');
}

function scheduleLandingSettingsColorDistortion() {
  clearTimeout(landingSettingsColorDistortionTimer);
  if (matchMedia('(prefers-reduced-motion: reduce)').matches) return;
  const delay = 4500 + Math.random() * 8500;
  landingSettingsColorDistortionTimer = setTimeout(() => {
    const settingsAreOpen = landingComputerScreenPortal.classList.contains('is-settings-open');
    if (settingsAreOpen && document.visibilityState === 'visible') {
      landingComputerSettingsHost.classList.remove('terminal-color-distortion');
      void landingComputerSettingsHost.offsetWidth;
      landingComputerSettingsHost.classList.add('terminal-color-distortion');
      updateLandingSettingsWave();
      clearInterval(landingSettingsColorWaveTimer);
      landingSettingsColorWaveTimer = setInterval(updateLandingSettingsWave, 72);
      const burstDuration = 300 + Math.random() * 120;
      landingSettingsColorDistortionBurstTimer = setTimeout(() => {
        clearInterval(landingSettingsColorWaveTimer);
        landingSettingsColorWaveTimer = 0;
        landingSettingsWaveMap.setAttribute('scale', '0');
        landingComputerSettingsHost.classList.remove('terminal-color-distortion');
        scheduleLandingSettingsColorDistortion();
      }, burstDuration);
      return;
    }
    scheduleLandingSettingsColorDistortion();
  }, delay);
}

function solveLandingLinearSystem(matrix, values) {
  const size = values.length;
  const augmented = matrix.map((row, index) => [...row, values[index]]);
  for (let column = 0; column < size; column += 1) {
    let pivot = column;
    for (let row = column + 1; row < size; row += 1) {
      if (Math.abs(augmented[row][column]) > Math.abs(augmented[pivot][column])) pivot = row;
    }
    [augmented[column], augmented[pivot]] = [augmented[pivot], augmented[column]];
    const divisor = augmented[column][column];
    if (Math.abs(divisor) < 1e-10) throw new Error('Unable to calculate screen perspective');
    for (let entry = column; entry <= size; entry += 1) augmented[column][entry] /= divisor;
    for (let row = 0; row < size; row += 1) {
      if (row === column) continue;
      const factor = augmented[row][column];
      for (let entry = column; entry <= size; entry += 1) {
        augmented[row][entry] -= factor * augmented[column][entry];
      }
    }
  }
  return augmented.map((row) => row[size]);
}

function landingQuadMatrix(width, height, quad) {
  const source = [[0, 0], [width, 0], [width, height], [0, height]];
  const equations = [];
  const values = [];
  source.forEach(([x, y], index) => {
    const [targetX, targetY] = quad[index];
    equations.push([x, y, 1, 0, 0, 0, -targetX * x, -targetX * y]);
    values.push(targetX);
    equations.push([0, 0, 0, x, y, 1, -targetY * x, -targetY * y]);
    values.push(targetY);
  });
  const [a, b, c, d, e, f, g, h] = solveLandingLinearSystem(equations, values);
  return `matrix3d(${a},${d},0,${g},${b},${e},0,${h},0,0,1,0,${c},${f},0,1)`;
}

function getLandingComputerScreenQuad() {
  return [...landingComputerTransformProbe.children].map((point) => {
    const rect = point.getBoundingClientRect();
    return [rect.left, rect.top];
  });
}

function animateLandingComputerPortal(width, height, totalDuration, attachDuration, endQuad) {
  if (!totalDuration) {
    landingComputerScreenPortal.style.transform = landingQuadMatrix(width, height, endQuad);
    landingComputerScreenPortal.classList.add('is-active');
    return Promise.resolve();
  }
  const startedAt = performance.now();
  const expandStart = Math.max(0, attachDuration - LANDING_SCREEN_PHASE_OVERLAP);
  const expandDuration = Math.max(1, totalDuration - expandStart);
  let releaseQuad = null;
  return new Promise((resolve) => {
    const animate = (now) => {
      const elapsed = now - startedAt;
      let anchorQuad;
      if (elapsed < attachDuration) {
        anchorQuad = getLandingComputerScreenQuad();
      } else {
        if (!releaseQuad) {
          releaseQuad = getLandingComputerScreenQuad();
          landingComputerScreenPortal.classList.add('is-active');
        }
        anchorQuad = releaseQuad;
      }
      const progress = Math.max(0, Math.min(1, (elapsed - expandStart) / expandDuration));
      const eased = 1 - Math.pow(1 - progress, 3);
      const currentQuad = anchorQuad.map(([startX, startY], index) => [
        startX + (endQuad[index][0] - startX) * eased,
        startY + (endQuad[index][1] - startY) * eased,
      ]);
      landingComputerScreenPortal.style.transform = landingQuadMatrix(width, height, currentQuad);
      if (elapsed < totalDuration) {
        requestAnimationFrame(animate);
      } else {
        landingComputerScreenPortal.style.transform = landingQuadMatrix(width, height, endQuad);
        resolve();
      }
    };
    requestAnimationFrame(animate);
  });
}

$('btn-lab-settings').onclick = async () => {
  if (landingViewState === 'settings-entering' || landingComputerEntryActive) return;
  closeLandingLibraryPortal();
  landingComputerEntryActive = true;
  setLandingViewState('settings-entering');
  landingDestinationNav.classList.add('is-settings-overlay');
  document.body.append(landingDestinationNav);
  const button = $('btn-lab-settings');
  button.setAttribute('aria-busy', 'true');
  stopLandingHoverLightFlicker();
  setLandingCamera('computer');
  const portalRect = landingComputerScreenPortal.getBoundingClientRect();
  const startQuad = getLandingComputerScreenQuad();
  const endQuad = [[0, 0], [innerWidth, 0], [innerWidth, innerHeight], [0, innerHeight]];
  landingComputerScreenPortal.classList.remove('is-releasing');
  landingComputerScreenPortal.style.transition = 'none';
  landingComputerScreenPortal.style.transform = landingQuadMatrix(portalRect.width, portalRect.height, startQuad);
  void landingComputerScreenPortal.offsetWidth;
  const duration = matchMedia('(prefers-reduced-motion: reduce)').matches ? 0 : LANDING_SCREEN_ENTRY_DURATION;
  landingScreen.classList.add('camera-computer-entering');
  const attachDuration = duration ? LANDING_SCREEN_ATTACH_DURATION : 0;
  await animateLandingComputerPortal(
    portalRect.width,
    portalRect.height,
    duration,
    attachDuration,
    endQuad,
  );
  landingComputerSettingsHost.append(landingSettingsPage);
  landingComputerScreenPortal.setAttribute('aria-hidden', 'false');
  const orbDuration = duration ? LANDING_SETTINGS_ORB_DURATION : 0;
  landingComputerScreenPortal.classList.add('is-settings-open');
  if (orbDuration) landingComputerScreenPortal.classList.add('is-settings-switching');
  landingComputerScreenPortal.style.transform = '';
  await new Promise((resolve) => setTimeout(resolve, orbDuration));
  landingComputerScreenPortal.classList.remove('is-settings-switching');
  scheduleLandingSettingsColorDistortion();
  landingScreen.classList.remove('camera-computer-entering');
  button.removeAttribute('aria-busy');
  landingComputerEntryActive = false;
  setLandingViewState('settings');
};

function closeLandingComputerSettings() {
  stopLandingSettingsColorDistortion();
  landingSettingsPlaceholder.after(landingSettingsPage);
  landingComputerScreenPortal.classList.remove('is-settings-open', 'is-settings-switching', 'is-active', 'is-releasing');
  landingComputerScreenPortal.setAttribute('aria-hidden', 'true');
  landingComputerScreenPortal.style.transition = '';
  landingComputerScreenPortal.style.transform = '';
  landingDestinationNav.classList.remove('is-settings-overlay');
  landingDestinationNavHome.after(landingDestinationNav);
  setLandingViewState('home');
  setLandingCamera('overview');
}

function enterTestFlow() {
  setLandingViewState('test');
  $('test-entry-screen').classList.add('hidden');
  $('test-layout').classList.remove('hidden');
  setTestScreenFocus('code');
  toggleImportPopover(false);
  showTestDestinationNav();
  renderCodeSlideDrawer();
  $('app-content').classList.remove('landing-active');
  landingScreen.classList.remove('camera-microscope-entering');

  if (!currentEnvId) {
    $('versions-timeline').innerHTML = '<div class="report-hint" style="margin:0;">建立環境並執行第一次測試後，這裡會顯示程式碼的版本歷程。</div>';
    $('versions-diff-area').innerHTML = '';
    $('report-run-picker').innerHTML = '';
    $('coverage-trend-chart').innerHTML = '';
    $('report-content').innerHTML = '<div class="report-hint" style="margin:0;">建立環境並執行第一次測試後，這裡會顯示測試報告。</div>';
  }
}

$('btn-landing-new').onclick = () => {
  document.querySelectorAll('.entry-left .entry-tile').forEach((b) => b.classList.remove('active'));
  $('btn-landing-new').classList.add('active');
  setLandingCamera('desk');
  showEntryRightTopView('source');
};
function openImportFromEntry(e, mode) {
  e.stopPropagation();
  currentEnvId = null;
  syncCurrentEnvUi();
  enterTestFlow();
  setImportMode(mode);
  toggleImportPopover(true);
}
$('btn-entry-upload').onclick = (e) => openImportFromEntry(e, 'upload');
$('btn-entry-github').onclick = (e) => openImportFromEntry(e, 'github');
$('btn-entry-ai').onclick = (e) => openImportFromEntry(e, 'ai');
$('btn-entry-blank').onclick = () => {
  enterTestFlow();
  startBlankCode();
};

$('btn-landing-existing').onclick = async () => {
  document.querySelectorAll('.entry-left .entry-tile').forEach((b) => b.classList.remove('active'));
  $('btn-landing-existing').classList.add('active');
  setLandingCamera('cabinet');
  showEntryRightTopView('picker');
  hide('env-picker-error');
  const sel = $('env-picker-select');
  sel.innerHTML = '<option value="">載入中…</option>';
  try {
    const resp = await fetch(appUrl('/api/environments'));
    const envs = await resp.json();
    if (!resp.ok) throw new Error(envs.detail || '載入失敗');
    sel.innerHTML = '';
    if (!envs.length) {
      sel.innerHTML = '<option value="">（還沒有任何環境，請先建立新環境）</option>';
      return;
    }
    envs.forEach((env) => {
      const opt = document.createElement('option');
      opt.value = env.id;
      opt.textContent = `${env.name}（${env.func_name}）`;
      sel.appendChild(opt);
    });
  } catch (err) {
    $('env-picker-error').textContent = err.message;
    show('env-picker-error');
  }
};

$('btn-env-picker-open').onclick = () => {
  const envId = $('env-picker-select').value;
  if (envId) openEnvironment(envId);
};

function applyEnvironmentConfigToParamTable(env) {
  $('domain-context').value = env.domain_context || '';
  parsedRequirements = env.parsed_requirements || [];
  requirementAmbiguities = [];
  renderParsedRequirements();
  $('param-table').querySelector('tbody').innerHTML = '';
  const fn = analyzeResult.functions[selectedFuncIdx];
  const freeVars = new Set(fn.free_vars || []);
  const savedTypes = Object.keys(env.domain_types || {}).length ? env.domain_types : fn.param_types;
  Object.entries(savedTypes || {}).forEach(([name, typ]) => {
    const bounds = env.domain_bounds[name];
    addParamRow({
      name, typ,
      lo: bounds ? bounds[0] : '',
      hi: bounds ? bounds[1] : '',
      boolRestrict: boundsToBoolRestrict(bounds),
      nameEditable: false,
      isFreeVar: freeVars.has(name),
    });
  });
}

async function openEnvironment(envId) {
  switchPage('test');
  try {
    const resp = await fetch(appUrl(`/api/environments/${envId}`));
    const env = await resp.json();
    if (!resp.ok) throw new Error(env.detail || '載入環境失敗');

    resetWorkspaceState(); // 先清掉上一個環境留下的鎖定／執行狀態
    notebookQuiet = true; // 載入既有的需求／版本，不算「新增」
    currentEnvId = env.id;
    syncCurrentEnvUi();
    sourceLabel = env.name;
    setSourceCode(env.source_code);
    enterTestFlow();
    // 需求文字不論有沒有選函式都要帶回來
    $('domain-context').value = env.domain_context || '';
    parsedRequirements = env.parsed_requirements || [];
    requirementAmbiguities = [];
    renderParsedRequirements();
    $('param-table').querySelector('tbody').innerHTML = '';

    // 有存測試函式、且程式碼還找得到它：直接蓋上蓋玻片；否則以可編輯的原始碼開啟
    let locked = false;
    if (env.func_name) {
      try {
        const analyzeResp = await fetch(appUrl('/api/analyze'), {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ source_code: env.source_code }),
        });
        const analyzed = await analyzeResp.json();
        const idx = analyzeResp.ok ? analyzed.functions.findIndex((f) => f.name === env.func_name) : -1;
        if (idx >= 0) {
          analyzeResult = analyzed;
          selectedFuncIdx = idx;
          lockCurrentSourceCode(env.source_code);
          renderStep1FuncPicker();
          renderConfigStep();
          applyEnvironmentConfigToParamTable(env);
          highlightLockedFunction(analyzeResult.functions[selectedFuncIdx].name);
          locked = true;
        }
      } catch (err) { /* 分析失敗就以可編輯的原始碼開啟 */ }
    }

    await showPersistentReportForEnv(env.id);
    document.querySelectorAll('.code-tab').forEach((el) => el.classList.remove('hidden'));
    goToStep(locked ? 2 : 1);
    notebookQuiet = false;
    resetNotebookBaseline();
  } catch (err) {
    notebookQuiet = false;
    if (landingViewState === 'test-entering') resetLandingHomeState();
    alert(err.message);
  }
}

var currentEnvVersions = []; // var：載入初期 updateNotebookCounts 可能先被呼叫

async function refreshVersionsTab(envId) {
  try {
    const resp = await fetch(appUrl(`/api/environments/${envId}/versions`));
    const versions = await resp.json();
    if (!resp.ok) throw new Error(versions.detail || '載入版本失敗');
    currentEnvVersions = versions;
    renderVersionsTimeline(versions);
    updateNotebookCounts();
  } catch (err) {
    $('versions-timeline').innerHTML = `<div class="report-hint">${escapeHtml(err.message)}</div>`;
  }
}

function renderVersionsTimeline(versions) {
  const container = $('versions-timeline');
  const ticks = $('versions-rail-ticks');
  container.innerHTML = '';
  ticks.innerHTML = '';
  const ordered = versions.slice().reverse();
  ordered.forEach((v, displayIdx) => {
    const realIdx = versions.length - 1 - displayIdx;
    const isHead = realIdx === versions.length - 1;
    const row = document.createElement('div');
    row.className = 'version-row';
    row.dataset.versionIdx = realIdx;
    row.innerHTML = `
      <div class="version-dot-col">
        <div class="version-dot${isHead ? ' version-dot-head' : ''}"></div>
        ${displayIdx < ordered.length - 1 ? '<div class="version-line"></div>' : ''}
      </div>
      <div class="version-info">
        <div class="version-hash"><code>${v.source_hash.slice(0, 8)}</code>${isHead ? ' <span class="bool-badge">HEAD</span>' : ''}</div>
        <div class="hint" style="margin:.125rem 0 0;">${fmtTime(v.created_at)}</div>
      </div>
    `;
    row.onclick = () => showVersionDiff(realIdx);
    container.appendChild(row);
    const tick = document.createElement('div');
    tick.className = 'versions-rail-tick' + (isHead ? ' tick-head' : '');
    ticks.appendChild(tick);
  });
  resetVersionRowScale();
  if (versions.length) showVersionDiff(versions.length - 1);
}

const VERSIONS_ROW_ACTIVE_BASE = 1.05;
function resetVersionRowScale() {
  document.querySelectorAll('#versions-rail-panel .version-row').forEach((row) => {
    row.style.transform = row.classList.contains('active')
      ? `scale(${VERSIONS_ROW_ACTIVE_BASE})` : 'scale(1)';
  });
}

let versionsRailMagnifyBound = false;
function attachVersionsRailMagnify() {
  if (versionsRailMagnifyBound) return;
  versionsRailMagnifyBound = true;
  const panel = $('versions-rail-panel');
  const RADIUS = 3.75 * parseFloat(getComputedStyle(document.documentElement).fontSize);
  const MAX_BOOST = 0.14;
  panel.addEventListener('mousemove', (e) => {
    panel.querySelectorAll('.version-row').forEach((row) => {
      const rect = row.getBoundingClientRect();
      const dist = Math.abs(e.clientY - (rect.top + rect.height / 2));
      const boost = Math.max(0, 1 - dist / RADIUS) * MAX_BOOST;
      const base = row.classList.contains('active') ? VERSIONS_ROW_ACTIVE_BASE : 1;
      row.style.transform = `scale(${(base + boost).toFixed(3)})`;
    });
  });
  panel.addEventListener('mouseleave', resetVersionRowScale);
}
attachVersionsRailMagnify();

// 版本比較對象：'prev'＝所選版本相對於前一版的變更；'current'＝所選版本 → 編輯區目前的程式碼（含未儲存修改）
let versionCompareMode = 'prev';
let selectedVersionIdx = null;
let versionDiffSeq = 0;

async function showVersionDiff(idx) {
  selectedVersionIdx = idx;
  document.querySelectorAll('.version-row').forEach((el) => {
    el.classList.toggle('active', Number(el.dataset.versionIdx) === idx);
  });
  resetVersionRowScale();
  const out = $('versions-diff-area');
  const seq = ++versionDiffSeq; // 快速切換時只採用最後一次的結果
  if (versionCompareMode === 'prev' && idx <= 0) {
    out.innerHTML = '<div class="report-hint" style="margin:0;">這是最早的版本，沒有更早的版本可以比較。可切換成「與目前程式碼」比較。</div>';
    return;
  }
  if (!out.querySelector('.diff-viewer')) out.innerHTML = '<div class="report-hint" style="margin:0;">載入中…</div>';
  try {
    let resp;
    if (versionCompareMode === 'current') {
      resp = await fetch(appUrl(`/api/environments/${currentEnvId}/versions/${currentEnvVersions[idx].id}/diff-current`), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ source_code: $('source-code').value }),
      });
    } else {
      const from = currentEnvVersions[idx - 1].id;
      const to = currentEnvVersions[idx].id;
      resp = await fetch(appUrl(`/api/environments/${currentEnvId}/diff?from=${from}&to=${to}`));
    }
    const data = await resp.json();
    if (seq !== versionDiffSeq) return;
    if (!resp.ok) throw new Error(data.detail || '比較失敗');
    out.innerHTML = renderDiffHtml(data.diff, versionCompareMode === 'current' ? '（跟目前的程式碼完全相同）' : '（跟上一版完全相同）');
  } catch (err) {
    if (seq !== versionDiffSeq) return;
    out.innerHTML = `<div class="report-hint" style="margin:0;">載入失敗：${escapeHtml(err.message)}</div>`;
  }
}

function setVersionCompareMode(mode) {
  versionCompareMode = mode;
  document.querySelectorAll('.versions-compare-btn').forEach((b) => {
    const on = b.dataset.compare === mode;
    b.classList.toggle('active', on);
    b.setAttribute('aria-checked', String(on));
  });
  if (selectedVersionIdx != null && currentEnvVersions[selectedVersionIdx]) showVersionDiff(selectedVersionIdx);
}
document.querySelectorAll('.versions-compare-btn').forEach((b) => {
  b.onclick = () => setVersionCompareMode(b.dataset.compare);
});
// 「與目前程式碼」模式下，編輯區一改就重新比較（面板開著、停在版本頁時）
let versionLiveTimer = null;
function refreshVersionCompareIfLive() {
  if (versionCompareMode !== 'current' || !notebookOpen || notebookPage !== 'versions') return;
  if (selectedVersionIdx == null || !currentEnvVersions[selectedVersionIdx]) return;
  clearTimeout(versionLiveTimer);
  versionLiveTimer = setTimeout(() => showVersionDiff(selectedVersionIdx), 400);
}
$('source-code').addEventListener('input', refreshVersionCompareIfLive);

function renderDiffHtml(diffText, emptyText = '（跟上一版完全相同）') {
  if (!diffText) {
    return `<div class="report-hint" style="margin:0;">${emptyText}</div>`;
  }
  const lines = diffText.replace(/\n$/, '').split('\n');
  let oldNo = 0;
  let newNo = 0;
  const rows = [];
  for (const line of lines) {
    if (line.startsWith('+++') || line.startsWith('---')) continue;
    const hunk = /^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/.exec(line);
    if (hunk) {
      oldNo = Number(hunk[1]);
      newNo = Number(hunk[2]);
      rows.push(`<div class="diff-hunk-row">${escapeHtml(line)}</div>`);
      continue;
    }
    const marker = line.slice(0, 1) || ' ';
    const content = line.slice(1);
    let rowCls = 'diff-row';
    let lOld = '';
    let lNew = '';
    if (marker === '+') {
      rowCls += ' diff-row-add';
      lNew = String(newNo++);
    } else if (marker === '-') {
      rowCls += ' diff-row-del';
      lOld = String(oldNo++);
    } else {
      lOld = String(oldNo++);
      lNew = String(newNo++);
    }
    const code = highlightPython(content) || '&nbsp;';
    rows.push(
      `<div class="${rowCls}">` +
        `<div class="diff-lineno">${lOld}</div>` +
        `<div class="diff-lineno">${lNew}</div>` +
        `<div class="diff-marker">${marker === ' ' ? '' : marker}</div>` +
        `<div class="diff-code">${code}</div>` +
      `</div>`
    );
  }
  return `<div class="diff-viewer">${rows.join('')}</div>`;
}

async function showPersistentReportForEnv(envId) {
  await refreshVersionsTab(envId);
  await refreshRequirementVersionsPicker(envId);
  await refreshRunPicker(envId);
}

function runStatusLabel(status) {
  return { queued: '排隊中', running: '執行中', succeeded: '已完成', failed: '失敗', cancelled: '已取消' }[status] || status;
}

let currentEnvRuns = [];
let selectedReportRun = null;

function configureRunVisualizationButton(run, raw) {
  const btn = $('btn-replay-report-run');
  const actionBtn = $('btn-report-run-action');
  selectedReportRun = run || null;
  if (!run) {
    btn.textContent = '重播';
    btn.disabled = true;
    actionBtn.disabled = true;
    actionBtn.innerHTML = trashIconSvg();
    return;
  }
  if (run.status === 'running' || run.status === 'queued') {
    btn.textContent = '查看';
    btn.disabled = !run.ifl_job_id;
    actionBtn.title = '停止測試';
    actionBtn.setAttribute('aria-label', '停止測試');
    actionBtn.innerHTML = stopIconSvg();
  } else {
    btn.textContent = '重播';
    btn.disabled = !raw;
    actionBtn.title = '刪除測試';
    actionBtn.setAttribute('aria-label', '刪除測試');
    actionBtn.innerHTML = trashIconSvg();
  }
  actionBtn.disabled = false;
}

function stopIconSvg() {
  return '<svg viewBox="0 0 24 24" aria-hidden="true"><rect x="6" y="5" width="4" height="14" rx="1"></rect><rect x="14" y="5" width="4" height="14" rx="1"></rect></svg>';
}

function trashIconSvg() {
  return '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M8 3h8l1 2h4v2H3V5h4l1-2Zm-2 6h12l-1 12H7L6 9Zm3 2v7h2v-7H9Zm4 0v7h2v-7h-2Z"></path></svg>';
}

async function refreshRunPicker(envId) {
  let runs = [];
  try {
    const resp = await fetch(appUrl(`/api/environments/${envId}/runs`));
    runs = await resp.json();
    if (!resp.ok) throw new Error(runs.detail || '載入執行紀錄失敗');
  } catch (err) {
    $('report-content').innerHTML = `<div class="report-hint">${escapeHtml(err.message)}</div>`;
    return;
  }
  currentEnvRuns = runs;
  renderReportRunPicker(runs);
  renderCoverageTrendChart(runs);
  if (!runs.length) {
    configureRunVisualizationButton(null, null);
    vizReplay.latestRaw = null;
  }
  if (runs.length) {
    await loadRunIntoReport(runs[0].id);
  } else {
    $('report-content').innerHTML = '<div class="report-hint">這個環境還沒有任何執行紀錄。</div>';
  }
}

function renderReportRunPicker(runs) {
  const sel = $('report-run-picker');
  sel.innerHTML = '';
  runs.forEach((r) => {
    const opt = document.createElement('option');
    opt.value = r.id;
    const cov = r.coverage_pct != null ? `${r.coverage_pct}%` : '—';
    const versionLabel = r.version_hash ? `版本 ${r.version_hash.slice(0, 8)}` : '';
    opt.textContent = `${fmtTime(r.created_at)} · ${runStatusLabel(r.status)} · ${cov}` +
      (versionLabel ? ` · ${versionLabel}` : '');
    sel.appendChild(opt);
  });
  sel.onchange = () => loadRunIntoReport(sel.value);
}

async function getRequirementsForRun(run) {
  if (!run.requirement_version_id) return parsedRequirements;
  try {
    const resp = await fetch(appUrl(
      `/api/environments/${run.env_id}/requirement-versions/${run.requirement_version_id}`
    ));
    if (!resp.ok) return parsedRequirements;
    const data = await resp.json();
    return data.requirements || parsedRequirements;
  } catch (err) {
    return parsedRequirements;
  }
}

function renderPartialProgressReport(progress) {
  const iter = progress.iteration ?? 0;
  const maxIter = progress.max_iterations ?? 0;
  const count = progress.test_case_count ?? 0;
  const parts = [
    '<div class="report-hint" style="margin:0 0 .625rem;">測試已中斷，沒有完整報告——以下是中斷當下的進度：</div>',
    '<div class="stat-row">' +
      `<div class="stat"><div class="stat-num">${iter}${maxIter ? ` / ${maxIter}` : ''}</div><div class="stat-label">迭代次數</div></div>` +
      `<div class="stat"><div class="stat-num">${count}</div><div class="stat-label">已產生測試案例數</div></div>` +
    '</div>',
  ];
  if (progress.latest_case) {
    const rows = Object.entries(progress.latest_case)
      .filter(([k]) => !k.startsWith('_'))
      .map(([k, v]) => `<tr><td class="vc-var">${escapeHtml(k)}</td><td>${escapeHtml(String(v))}</td></tr>`)
      .join('');
    parts.push(
      '<div class="viz-candidate"><div class="viz-candidate-head"><span>最後一筆測試案例</span></div>' +
      `<table class="viz-candidate-table"><tbody>${rows}</tbody></table></div>`
    );
  }
  return parts.join('');
}

async function loadRunIntoReport(runId) {
  currentRunId = runId;
  $('report-run-picker').value = runId;
  renderCoverageTrendChart(currentEnvRuns);
  try {
    const resp = await fetch(appUrl(`/api/runs/${runId}`));
    const data = await resp.json();
    if (!resp.ok) {
      $('report-content').innerHTML = `<div class="report-hint">${escapeHtml(data.detail || '這次執行還沒有結果')}</div>`;
      return;
    }
    configureRunVisualizationButton(data.run, data.raw);
    if (!data.raw) {
      if (data.run.status === 'cancelled' && data.partial_progress) {
        $('report-content').innerHTML = renderPartialProgressReport(data.partial_progress);
        return;
      }
      $('report-content').innerHTML = data.run.status === 'running' || data.run.status === 'queued'
        ? '<div class="report-hint">這次測試仍在執行。按「查看生成測試」可回到即時生成畫面。</div>'
        : `<div class="report-hint">這次測試沒有可用的最終結果（${escapeHtml(data.run.status)}）。</div>`;
      return;
    }
    const requirementsForRun = await getRequirementsForRun(data.run);
    renderRunData(data.summary, data.raw, requirementsForRun);
    vizReplay.latestRaw = data.raw;
  } catch (err) {
    $('report-content').innerHTML = `<div class="report-hint">載入失敗：${escapeHtml(err.message)}</div>`;
  }
}

$('btn-replay-report-run').onclick = () => {
  if (!selectedReportRun) return;
  if (selectedReportRun.status === 'running' || selectedReportRun.status === 'queued') {
    if (!selectedReportRun.ifl_job_id) return;
    if (ws) { ws.close(); ws = null; }
    currentRunId = selectedReportRun.id;
    currentJobId = selectedReportRun.ifl_job_id;
    loadVizEvents([], 'live');
    switchCodeTab('locked');
    goToStep(4);
    openStream(currentJobId);
    return;
  }
  if (!vizReplay.latestRaw) return;
  loadVizEvents(visualizationEventsForResult(vizReplay.latestRaw), 'replay', true);
  switchCodeTab('locked');
  goToStep(4);
};

$('btn-report-run-action').onclick = async () => {
  const run = selectedReportRun;
  if (!run) return;
  const actionBtn = $('btn-report-run-action');
  actionBtn.disabled = true;
  try {
    const active = run.status === 'running' || run.status === 'queued';
    const resp = await fetch(
      appUrl(active ? `/api/runs/${run.id}/cancel` : `/api/runs/${run.id}`),
      { method: active ? 'POST' : 'DELETE', headers: csrfHeaders() }
    );
    const data = await resp.json();
    if (!resp.ok) throw new Error(data.detail || (active ? '停止測試失敗' : '刪除測試失敗'));
    if (active && currentJobId === run.ifl_job_id && ws) {
      ws.close();
      ws = null;
    }
    if (!active && currentRunId === run.id) {
      loadVizEvents([], 'idle');
      vizReplay.latestRaw = null;
    }
    await refreshRunPicker(run.env_id);
  } catch (err) {
    actionBtn.disabled = false;
    alert(err.message);
  }
};

const COVERAGE_TREND_SERIES = [
  { key: 'raw_coverage_pct', color: 'var(--brand)', label: 'Raw MC/DC' },
  { key: 'feasible_coverage_pct', color: '#f97316', label: '可行 MC/DC' },
  { key: 'requirement_trace_pct', color: '#06b6d4', label: '需求追溯' },
];

function renderCoverageTrendChart(runs) {
  const container = $('coverage-trend-chart');
  const points = runs.filter((r) => r.raw_coverage_pct != null).slice().reverse();

  if (points.length < 2) {
    container.innerHTML = '<div class="report-hint" style="margin:0 0 .75rem;">至少需要兩次有覆蓋率的執行紀錄才能畫出趨勢線。</div>';
    return;
  }

  const rootRem = parseFloat(getComputedStyle(document.documentElement).fontSize);
  const chartScale = rootRem / 16;
  const W = Math.max(20 * rootRem, container.clientWidth || 35 * rootRem);
  const H = 150 * chartScale;
  const padL = 34 * chartScale, padR = 14 * chartScale;
  const padT = 14 * chartScale, padB = 22 * chartScale;
  const plotW = W - padL - padR;
  const plotH = H - padT - padB;
  const colWidth = plotW / Math.max(1, points.length - 1);
  const xFor = (i) => padL + (points.length === 1 ? plotW / 2 : colWidth * i);
  const yFor = (v) => padT + plotH - (plotH * v) / 100;

  const gridLines = [0, 25, 50, 75, 100].map((v) => `
    <line x1="${padL}" y1="${yFor(v)}" x2="${W - padR}" y2="${yFor(v)}" stroke="#e2e8f0" stroke-width="1" stroke-dasharray="2,3"/>
    <text x="${padL - 8 * chartScale}" y="${yFor(v) + 3 * chartScale}" font-size="${10 * chartScale}" fill="#94a3b8" text-anchor="end">${v}%</text>
  `).join('');

  const seriesSvg = COVERAGE_TREND_SERIES.map((s) => {
    const segments = [];
    let seg = [];
    points.forEach((p, i) => {
      const v = p[s.key];
      if (v == null) { if (seg.length) { segments.push(seg); seg = []; } return; }
      seg.push(`${xFor(i)},${yFor(v)}`);
    });
    if (seg.length) segments.push(seg);
    const lines = segments.map((pts) => `
      <polyline points="${pts.join(' ')}" fill="none"
        style="stroke:${s.color}; stroke-width:2; stroke-linecap:round; stroke-linejoin:round;"/>
    `).join('');
    const dots = points.map((p, i) => {
      const v = p[s.key];
      if (v == null) return '';
      const isSelected = p.id === currentRunId;
      return `<circle cx="${xFor(i)}" cy="${yFor(v)}" r="${(isSelected ? 5 : 3) * chartScale}"
        style="fill:${isSelected ? '#fff' : s.color}; stroke:${s.color}; stroke-width:2;"/>`;
    }).join('');
    return lines + dots;
  }).join('');

  const hitZones = points.map((p, i) => `
    <rect class="trend-dot-hit" data-run-id="${p.id}" data-idx="${i}"
      x="${xFor(i) - colWidth / 2}" y="${padT}" width="${colWidth}" height="${plotH}" fill="transparent"/>
  `).join('');

  const legend = COVERAGE_TREND_SERIES.map((s) => `
    <span style="display:inline-flex; align-items:center; gap:.25rem; margin-right:.875rem;">
      <span style="width:.625rem; height:.625rem; border-radius:.125rem; background:${s.color}; display:inline-block;"></span>${s.label}
    </span>
  `).join('');

  container.innerHTML = `
    <div style="font-size:.75rem; color:#475569; margin-bottom:.25rem;">${legend}</div>
    <svg viewBox="0 0 ${W} ${H}" width="100%" height="${H}">
      ${gridLines}
      ${seriesSvg}
      ${hitZones}
    </svg>
    <div id="trend-tooltip" class="hint" style="margin:.125rem 0 .75rem; min-height:.9375rem;"></div>
  `;

  container.querySelectorAll('.trend-dot-hit').forEach((el) => {
    el.addEventListener('click', () => loadRunIntoReport(el.dataset.runId));
    el.addEventListener('mouseenter', () => {
      const p = points[Number(el.dataset.idx)];
      const parts = COVERAGE_TREND_SERIES
        .map((s) => (p[s.key] != null ? `${s.label} ${p[s.key]}%` : null))
        .filter(Boolean);
      $('trend-tooltip').textContent = `${fmtTime(p.created_at)} · ${parts.join('　')}`;
    });
    el.addEventListener('mouseleave', () => { $('trend-tooltip').textContent = ''; });
  });
}

new ResizeObserver(() => {
  if (currentEnvRuns.length) renderCoverageTrendChart(currentEnvRuns);
}).observe($('coverage-trend-chart'));
