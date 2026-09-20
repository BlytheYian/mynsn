
const $ = (id) => document.getElementById(id);

let analyzeResult = null;
let selectedFuncIdx = 0;
let currentJobId = null;
let ws = null;
let currentStep = 1;
// 目前作用中的環境／執行紀錄——建立新環境或從程式庫開啟既有環境後才會有值，
// 用來判斷常駐報告分頁要不要顯示、送出測試時要建立環境還是更新既有環境。
let currentEnvId = null;
let currentRunId = null;
let parsedRequirements = [];
let requirementAmbiguities = [];
const REQUIREMENT_DRAFTS_KEY = 'mynsn.requirementDrafts.v1';

// ── IFL 視覺化播放器 ─────────────────────────────────────────────
// 即時串流與歷史結果都轉成同一種事件，再由 reducer 還原畫面。
function initialVizState() {
  return { runStatus:'idle', activeLayer:null, stage:'', iteration:0, activeObligationId:null,
    obligations:{}, candidates:[], rawCoverage:0, feasibleCoverage:0, lastSequence:0,
    instrumented:0, instrumentationTotal:0, instrumentedCondition:null };
}

const vizReplay = { events:[], cursor:-1, state:initialVizState(), playing:false, speed:1,
  timer:null, mode:'idle', followLive:true, latestRaw:null, autoAdvance:false };

function cloneVizState(state) {
  return { ...state, obligations:{...state.obligations}, candidates:[...state.candidates] };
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
  }
  if (event.type === 'obligations_created') {
    p.obligations.forEach((o) => { next.obligations[o.id] = {...o, status:o.status || 'pending'}; });
  }
  if (event.type === 'gap_selected') {
    // 黃點只代表「此刻正在處理」；切換目標時，上一個未取得終態的 active
    // 必須回到 pending，不能讓多個歷史目標一直累積成黃點。
    if (next.activeObligationId && next.obligations[next.activeObligationId]?.status === 'active') {
      next.obligations[next.activeObligationId] = {...next.obligations[next.activeObligationId], status:'pending'};
    }
    next.activeObligationId = p.obligation_id;
    if (next.obligations[p.obligation_id]) next.obligations[p.obligation_id] = {...next.obligations[p.obligation_id], status:'active'};
  }
  if (event.type === 'candidate_generated') next.candidates.push(p);
  if (event.type === 'obligation_resolved' && next.obligations[p.obligation_id]) {
    next.obligations[p.obligation_id] = {...next.obligations[p.obligation_id], status:p.status, test_case:p.test_case || null};
  }
  if (event.type === 'coverage_updated') {
    next.rawCoverage = Number(p.raw || 0);
    next.feasibleCoverage = Number(p.feasible || 0);
  }
  if (event.type === 'run_completed') { next.runStatus='completed'; next.activeLayer=null; next.stage='completed'; }
  if (event.type === 'run_failed') { next.runStatus='failed'; next.activeLayer=null; next.stage='failed'; }
  return next;
}

function vizEvent(type, layer, stage, iteration, payload={}) {
  return { schema_version:1, sequence:vizReplay.events.length + 1, type, layer, stage, iteration, payload };
}

function renderVizState(state) {
  [1,2,3].forEach((layer) => {
    const node = $(`viz-layer-${layer}`);
    node.classList.toggle('active', state.activeLayer === layer);
    node.classList.toggle('done', state.runStatus === 'completed' || (state.activeLayer != null && layer < state.activeLayer));
  });
  const captions = {structure:'解析 Decision 與 Conditions', instrumentation:'插入條件觀測點', instrumentation_done:'插樁完成', gap_analysis:'選擇 MC/DC 缺口',
    test_generation:'生成候選測試', validation:'執行並驗證 Independence Pair', completed:'生成完成', failed:'生成失敗'};
  $('viz-pipeline-caption').textContent = captions[state.stage] || (state.runStatus === 'running' ? '引擎執行中' : '尚未開始');
  const active = state.obligations[state.activeObligationId];
  const instrumenting = state.stage === 'instrumentation' && state.instrumentedCondition;
  $('viz-current-main').textContent = instrumenting ? `插樁 ${state.instrumentedCondition.condition_id} · ${state.instrumentedCondition.expression}` : active ? `${active.condition_id || ''} · ${active.expression || active.id} · ${active.direction || ''}` :
    (state.runStatus === 'completed' ? '測試生成完成' : state.runStatus === 'running' ? '分析與生成測試中' : '等待開始生成測試');
  $('viz-current-sub').textContent = state.stage === 'instrumentation' ? `觀測點 ${state.instrumented} / ${state.instrumentationTotal || '?'}` : `Iteration ${state.iteration}`;
  $('viz-raw-coverage').textContent = `${Math.round(state.rawCoverage * 1000) / 10}%`;
  $('viz-feasible-coverage').textContent = `${Math.round(state.feasibleCoverage * 1000) / 10}%`;
  renderVizMatrix(state);
  renderVizCandidates(state);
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
  const cell = (o) => o ? `<div class="viz-obligation ${escapeHtml(o.status || 'pending')}" title="${escapeHtml(o.status || 'pending')}">${o.status === 'covered' ? '✓' : o.status === 'infeasible' ? '—' : o.status === 'active' ? '●' : o.status === 'pending' ? '○' : '!'}</div>` : '<div class="viz-obligation pending">○</div>';
  matrix.innerHTML = '<div class="viz-matrix-head">Condition</div><div class="viz-matrix-head">T→F</div><div class="viz-matrix-head">F→T</div>' +
    rows.map(([cid,g]) => `<div class="viz-condition" title="${escapeHtml(g.expression)}">${escapeHtml(cid)} · ${escapeHtml(g.expression)}</div>${cell(g.T2F)}${cell(g.F2T)}`).join('');
}

function renderVizCandidates(state) {
  const el = $('viz-candidates');
  if (!state.candidates.length) { el.innerHTML='<div class="viz-empty">候選案例會隨生成逐步出現</div>'; return; }
  el.innerHTML = state.candidates.slice(-5).map((c, i) => {
    const inputs = c.inputs || c.test_case || c;
    const clean = Object.fromEntries(Object.entries(inputs).filter(([k]) => !k.startsWith('_') && !['test_id','status'].includes(k)));
    return `<div class="viz-candidate"><div class="viz-candidate-head"><span>${escapeHtml(c.test_id || `T-${state.candidates.length - 4 + i}`)}</span><span class="viz-candidate-status">${escapeHtml(c.status || '候選')}</span></div><div class="viz-candidate-values">${escapeHtml(JSON.stringify(clean))}</div></div>`;
  }).join('');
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
        vizReplay.timer=setTimeout(()=>{ goToStep(5); switchCodeTab('report'); }, 500);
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
  pauseVizReplay(); vizReplay.events=events.map((e,i)=>({...e, sequence:i+1})); vizReplay.cursor=-1;
  vizReplay.state=initialVizState(); vizReplay.mode=mode; vizReplay.followLive=true;
  vizReplay.autoAdvance = mode === 'evidence';
  renderVizState(vizReplay.state);
  if (autoplay) playVizReplay(); else if (mode === 'live') seekVizReplay(vizReplay.events.length - 1);
}
function appendLiveVizEvent(event) {
  event.sequence=vizReplay.events.length+1; vizReplay.events.push(event);
  if (vizReplay.followLive) { vizReplay.state=reduceVizEvent(vizReplay.state,event); vizReplay.cursor=vizReplay.events.length-1; renderVizState(vizReplay.state); }
  else renderReplayControls();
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
  // 最後以引擎正式計算值校正，避免舊版結果或特殊狀態的分母語意不同。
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
    iteration:event.payload?.iteration ?? event.iteration ?? 0,
    payload:event.payload || {},
  }));
}

// 視覺化屬於「開始生成測試」後的第 4 步：搬進既有的右側步驟面板，
// 中間的「測試」分頁只保留鎖定程式碼。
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
  catch (err) { /* localStorage 不可用時維持本次頁面狀態 */ }
}

function restoreRequirementDraft() {
  const draft = loadRequirementDrafts()[requirementDraftKey()] || { text: '' };
  $('domain-context').value = draft.text || '';
  parsedRequirements = draft.item_format_version === 3 ? (draft.requirements || []) : [];
  requirementAmbiguities = draft.item_format_version === 3 ? (draft.ambiguities || []) : [];
  renderParsedRequirements();
}

const REQ_CATEGORY_LABELS = { input: '輸入', behavior: '行為', boundary: '邊界' };

// 表格列的 HTML——編輯中的目前需求（renderParsedRequirements）跟瀏覽某個歷史
// 需求快照（見下方版本選單）共用同一段畫法，不要各寫一份。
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

// 需求解析結果搬到左側程式碼區的「需求」分頁（跟缺口覆蓋明細同一套表格語彙）。
// Step 2 這裡只留一行輕量提示，完整內容（分類／需求描述／相關參數／模糊點）
// 都在分頁裡；呼叫端另外決定要不要順便切換過去（見 switchToRequirementsTab）。
// 這裡畫的永遠是「目前」（editable 那份，parsedRequirements）；瀏覽歷史快照
// 是另一條路徑（見 onRequirementsVersionPicked），選單切回「目前」時才會
// 重新呼叫這個函式。
function renderParsedRequirements() {
  const hasContent = parsedRequirements.length > 0 || requirementAmbiguities.length > 0;
  $('code-tab-requirements').classList.remove('hidden');

  const stepHint = $('requirement-summary-hint');
  stepHint.classList.toggle('hidden', parsedRequirements.length === 0);
  stepHint.textContent = parsedRequirements.length
    ? `已解析 ${parsedRequirements.length} 條需求，詳見左側「需求」分頁。` : '';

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

// 只有「使用者主動觸發生成」的當下才自動跳頁；還原草稿／載入既有環境時
// 只更新分頁內容跟顯示/隱藏，不要打斷使用者原本停留的分頁。
function switchToRequirementsTab() {
  if ($('test-layout').classList.contains('hidden')) return;
  switchCodeTab('requirements');
}

// ── 需求版本選單：對照程式碼的「版本」分頁，需求變更也留歷史紀錄
// （environments_routes.py 的 /requirement-versions），選單預設停在「目前」
// （編輯中那份，走 renderParsedRequirements），選到舊快照才改成唯讀顯示那個
// 快照的內容，並標出它實際被哪些程式碼版本的執行紀錄用過（見後端
// list_source_versions_for_requirement_version：透過 runs 表關聯，不是單純
// 比對時間先後）。
async function refreshRequirementVersionsPicker(envId) {
  const picker = $('requirements-version-picker');
  const aiPicker = $('requirement-ai-history-picker');
  try {
    const resp = await fetch(`/api/environments/${envId}/requirement-versions`);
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
    const resp = await fetch(`/api/environments/${currentEnvId}/requirement-versions/${rvId}`);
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
    const resp = await fetch(`/api/environments/${currentEnvId}/requirement-versions/${rvId}`);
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

// ── 程式碼編輯框：行數欄 + 語法上色 ───────────────────────────────────────
// 純 textarea 沒有行數也沒有顏色。行數欄跟編輯區並排、捲動同步；上色則是把
// textarea 文字設透明、只留游標，底下疊一層寫著上色後 HTML 的唯讀 <pre>，
// 兩層用同樣的 padding／字型對齊，捲動位置也用 JS 同步（標準的「透明
// textarea 疊在 <pre> 上」土炮做法，不需要額外套件或 CDN）。
// .value 是用程式改的（上傳／GitHub／AI 生成都直接指定），不會觸發 input
// 事件，所以任何地方要改內容都要走 setSourceCode()，不要直接改 .value。
const PY_KEYWORDS = new Set([
  'False', 'None', 'True', 'and', 'as', 'assert', 'async', 'await', 'break',
  'class', 'continue', 'def', 'del', 'elif', 'else', 'except', 'finally',
  'for', 'from', 'global', 'if', 'import', 'in', 'is', 'lambda', 'nonlocal',
  'not', 'or', 'pass', 'raise', 'return', 'try', 'while', 'with', 'yield',
]);

// 型別註解常見的內建型別／函式名稱（int、bool、str... 這些不是關鍵字，是一般
// 識別字，語法上跟自訂函式名沒兩樣，所以要另外列出來才會有顏色）。
const PY_BUILTINS = new Set([
  'int', 'float', 'bool', 'str', 'list', 'dict', 'tuple', 'set', 'frozenset',
  'bytes', 'complex', 'len', 'range', 'print', 'type', 'isinstance',
  'enumerate', 'zip', 'map', 'filter', 'sorted', 'sum', 'min', 'max', 'abs',
  'round', 'open', 'super', 'object', 'self',
]);

// 運算子／特殊符號：兩個字元的要放在前面優先比對，才不會被拆成兩個單字元符號
// （例如 -> 要整個吃掉，不能先吃掉 - 再吃掉 >）。
const PY_OPERATORS_2 = ['->', '==', '!=', '<=', '>=', '**', '//', '+=', '-=', '*=', '/=', ':='];
const PY_OPERATORS_1 = '+-*/%=<>:';

function escapeHtml(s) {
  return s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
}

// 簡易 Python 詞法上色：逐字元掃描字串／註解／數字／關鍵字／裝飾器，其餘照原樣
// 輸出。只是編輯器上色用，不追求完整語法解析，也完全不影響送到後端的原始碼。
function highlightPython(code, emphasizeNames) {
  const out = [];
  let i = 0;
  const n = code.length;
  while (i < n) {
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
}

$('source-code').addEventListener('input', refreshCodeEditor);
$('source-code').addEventListener('scroll', syncCodeScroll);
refreshCodeEditor();

// ── Tab 鍵縮排 ───────────────────────────────────────────────────────────
// 陽春 textarea 預設按 Tab 只會跳到下一個欄位。這裡攔截成一般 IDE 的行為：
// 沒有選取範圍就在游標插入 4 個空白；有選取（可能跨多行）則整段一起縮排，
// Shift+Tab 退縮排。setRangeText 是標準 API，改完手動 dispatch input 事件，
// 讓既有的行數／上色／即時偵測邏輯照常觸發。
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

// ── 原始碼區塊：「原始碼」／「已鎖定」兩個分頁 ─────────────────────────────
// 「原始碼」永遠可以改，但送出分析（進到第 2 步）之後，設定畫面顯示的函式／
// 條件都是當下那份程式碼的分析結果——如果使用者接著又在編輯框裡改東西，
// 側欄卻不會跟著變，兩邊就會對不上。「已鎖定」分頁固定顯示「送出分析當下」
// 那份唯讀快照，讓使用者清楚知道現在整個流程用的是哪一版，原始碼分頁則可以
// 繼續自由修改、準備下一次分析。
let lockedSourceCode = null;
let codeTab = 'edit';

function switchCodeTab(tab) {
  codeTab = tab;
  $('code-tab-edit').classList.toggle('active', tab === 'edit');
  $('code-tab-locked').classList.toggle('active', tab === 'locked');
  $('code-tab-requirements').classList.toggle('active', tab === 'requirements');
  $('code-tab-versions').classList.toggle('active', tab === 'versions');
  $('code-tab-report').classList.toggle('active', tab === 'report');
  $('code-pane-edit').classList.toggle('hidden', tab !== 'edit');
  $('code-pane-locked').classList.toggle('hidden', tab !== 'locked');
  $('code-pane-requirements').classList.toggle('hidden', tab !== 'requirements');
  $('code-pane-versions').classList.toggle('hidden', tab !== 'versions');
  $('code-pane-report').classList.toggle('hidden', tab !== 'report');
}

// ── 匯入懸浮框：上傳／GitHub／AI 生成收在程式碼框標題列的 SVG 按鈕後面 ─────────
function toggleImportPopover(forceOpen) {
  const pop = $('import-popover');
  const willOpen = forceOpen !== undefined ? forceOpen : pop.classList.contains('hidden');
  pop.classList.toggle('hidden', !willOpen);
  $('btn-import-toggle').classList.toggle('active', willOpen);
}
document.addEventListener('click', (e) => {
  const pop = $('import-popover');
  if (pop.classList.contains('hidden')) return;
  if (pop.contains(e.target) || $('btn-import-toggle').contains(e.target)) return;
  toggleImportPopover(false);
});

function updateLockedCodeLineNumbers() {
  const lineCount = $('source-code-locked').value.split('\n').length;
  const nums = [];
  for (let i = 1; i <= lineCount; i++) nums.push(i);
  $('code-linenos-locked').textContent = nums.join('\n');
}

// 目前選到的函式有哪些參數名稱——選函式之後，鎖定分頁的程式碼裡凡是出現這些
// 名稱的識別字都會額外標注出來，跟第 2 步的參數設定表對照著看。
function getCurrentParamNames() {
  if (!analyzeResult) return null;
  const fn = analyzeResult.functions[selectedFuncIdx];
  return fn ? new Set(Object.keys(fn.param_types)) : null;
}

function refreshLockedCodeEditor() {
  updateLockedCodeLineNumbers();
  $('code-highlight-locked').innerHTML = highlightPython($('source-code-locked').value, getCurrentParamNames()) + '\n';
}

function lockCurrentSourceCode(source) {
  lockedSourceCode = source;
  $('source-code-locked').value = source;
  refreshLockedCodeEditor();
  lockedHighlightRange = null;
  $('func-highlight-locked').innerHTML = '';
  $('source-code-locked').scrollTop = 0;
  $('source-code-locked').scrollLeft = 0;
  $('code-tab-locked').classList.remove('hidden');
  // 需求與測試報告是環境的常駐入口；重新分析時保留頁籤，報告內容仍由
  // 執行紀錄選單區分版本，不因尚未產生新結果而整個消失。
  $('code-tab-requirements').classList.remove('hidden');
  $('code-tab-report').classList.remove('hidden');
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
});

// ── 選函式時，在鎖定分頁把整個函式所在範圍標記出來、捲動過去 ────────────────
// 行號範圍純前端用縮排規則猜（頂層 def 開始，到下一個頂層 def/class/裝飾器
// 前一行結束），只是給使用者看的視覺輔助；真正切函式送給引擎分析是後端用
// ast 做的（suggest.extract_function_source），跟這裡的猜測互不影響。
let lockedHighlightRange = null; // { start, end }：目前標記的函式所在行號範圍（0-indexed）

// 行高／上邊距一律從實際算好的樣式讀，不要寫死數字——字型／樣式以後改了才不會
// 又跑掉一行。
function getLockedCodeMetrics() {
  const cs = getComputedStyle($('code-highlight-locked'));
  return { lineHeight: parseFloat(cs.lineHeight), paddingTop: parseFloat(cs.paddingTop) };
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
  // 邊界搜尋一定要從「真正的 def 那行」下一行開始找，不能從（可能已經往前跳過
  // 裝飾器的）start 下一行找——不然 start+1 會剛好又指回 def 這行本身，這行
  // 本身就符合「下一個函式開始」的判斷式，導致範圍整個縮成只剩裝飾器那一行。
  let end = lines.length - 1;
  for (let i = defLine + 1; i < lines.length; i++) {
    if (/^(def |class |@)/.test(lines[i])) { end = i - 1; break; }
  }
  while (end > start && lines[end].trim() === '') end--;
  return { start, end };
}

// 這個標記層自己沒有可捲動的內容（band 是 position:absolute，不會撐開
// scrollHeight），所以不能靠設它的 scrollTop 來跟著捲動——改成每次捲動都
// 用「目前 textarea 的 scrollTop」重新算 band 應該畫在哪，band 位置＝
// 文件座標減掉目前捲動量，直接跟著 textarea 的捲動狀態走。
function repositionLockedHighlightBand() {
  const layer = $('func-highlight-locked');
  if (!lockedHighlightRange) {
    layer.innerHTML = '';
    return;
  }
  let band = layer.querySelector('.band');
  if (!band) {
    band = document.createElement('div');
    band.className = 'band';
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
}

// ── 設定：各家 AI 供應商的金鑰／位址＋目前使用的 AI，都存在瀏覽器 localStorage ──
// 供應商金鑰只管「有沒有填」；實際要用哪個供應商、哪個模型是「目前使用的 AI」
// 這一個全域設定決定的，Step 3／AI 生成程式碼／AI 建議參數三個地方共用同一個
// 選擇，不會各自分開選。
const PROVIDER_CREDS_KEY = 'mynsn_provider_creds';
const LLM_PROVIDER_LABELS = { openai: 'OpenAI', anthropic: 'Anthropic', groq: 'Groq', ollama: 'Ollama（本機）' };
const LLM_DEFAULT_MODELS = {
  openai: 'gpt-4.1-mini',
  anthropic: 'claude-3-5-haiku-20241022',
  groq: 'llama-3.3-70b-versatile',
  ollama: 'llama3',
};
const LLM_PROVIDER_ORDER = ['openai', 'anthropic', 'groq', 'ollama'];
// 引擎（ifl_api／ifl_mcdc）目前支援的供應商——如果以後 mynsn 這邊比引擎先加了
// 新供應商，先把新的名字留在這個清單外面，Step 3 就會自動擋下來、顯示提示，
// 不會讓使用者送出一個引擎根本不認得的 provider。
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
    // 用 Object.assign 跟舊版存檔（沒有 groq 欄位）合併，不然舊使用者升級後
    // providerCreds.groq 會是 undefined，一讀 .api_key 就整頁掛掉。
    if (raw) return Object.assign(defaults, JSON.parse(raw));
  } catch (err) { /* localStorage 不可用或內容壞掉，用預設值 */ }
  return defaults;
}

let providerCreds = loadProviderCreds();

function saveProviderCreds() {
  try { localStorage.setItem(PROVIDER_CREDS_KEY, JSON.stringify(providerCreds)); } catch (err) { /* 忽略 */ }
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

// ── 目前使用的 AI：全域單一選擇，Step 3／AI 生成程式碼／AI 建議參數都讀這一個 ──
const ACTIVE_LLM_KEY = 'mynsn_active_llm';

function loadActiveLlm() {
  try {
    const raw = localStorage.getItem(ACTIVE_LLM_KEY);
    if (raw) return JSON.parse(raw);
  } catch (err) { /* 忽略，用預設值 */ }
  return { provider: '', model: '' };
}

let activeLlm = loadActiveLlm();

function saveActiveLlm() {
  try { localStorage.setItem(ACTIVE_LLM_KEY, JSON.stringify(activeLlm)); } catch (err) { /* 忽略 */ }
}

// 回傳目前實際可用的 AI；如果先前選的供應商金鑰後來被清掉了，自動退回第一個
// 還有設定的供應商，不會讓整個功能卡死。沒有任何供應商設定好時回傳 null。
function getActiveLlm() {
  const providers = availableProviders();
  if (!providers.length) return null;
  const provider = providers.includes(activeLlm.provider) ? activeLlm.provider : providers[0];
  const model = (provider === activeLlm.provider && activeLlm.model)
    ? activeLlm.model
    : (LLM_DEFAULT_MODELS[provider] || '');
  return { provider, model };
}

// 設定頁的「目前使用的 AI」選單──用「表單目前打的內容」判斷有哪些供應商可選
// （不是已存檔的 providerCreds），這樣使用者剛打完一組新金鑰、還沒按儲存，
// 選單也會馬上跟著更新，不用先存一次才看得到。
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
  // 選單重填後盡量保留原本選到的供應商（如果它還在清單裡），第一次填表時
  // 才用已存檔的 activeLlm 當預設值。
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
$('active-llm-provider').onchange = () => {
  $('active-llm-model').value = LLM_DEFAULT_MODELS[$('active-llm-provider').value] || '';
};
['settings-openai-key', 'settings-anthropic-key', 'settings-groq-key', 'settings-ollama-url'].forEach((id) => {
  $(id).addEventListener('input', populateActiveLlmPicker);
});

// Step 3／AI 生成程式碼那兩個地方不再各自選供應商，只顯示「目前使用的 AI」是誰。
function refreshLlmDisplays() {
  const active = getActiveLlm();
  [
    { labelId: 'llm-active-label', noProviderId: 'llm-no-provider', pickerId: 'llm-picker', engineOnly: true },
    { labelId: 'ai-active-label', noProviderId: 'ai-no-provider', pickerId: 'ai-picker', engineOnly: false },
  ].forEach(({ labelId, noProviderId, pickerId, engineOnly }) => {
    $(noProviderId).classList.toggle('hidden', !!active);
    $(pickerId).classList.toggle('hidden', !active);
    if (!active) return;
    $(labelId).textContent = `使用中：${LLM_PROVIDER_LABELS[active.provider]} · ${active.model}`;
    if (engineOnly) {
      const supported = ENGINE_SUPPORTED_PROVIDERS.includes(active.provider);
      $('llm-engine-warning').classList.toggle('hidden', supported);
      $('btn-generate').disabled = !supported;
    }
  });
}

function fillSettingsForm() {
  $('settings-openai-key').value = providerCreds.openai.api_key || '';
  $('settings-anthropic-key').value = providerCreds.anthropic.api_key || '';
  $('settings-groq-key').value = providerCreds.groq.api_key || '';
  $('settings-ollama-url').value = providerCreds.ollama.base_url || '';
  populateActiveLlmPicker();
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
  if (!$('active-llm-fields').classList.contains('hidden')) {
    activeLlm = {
      provider: $('active-llm-provider').value,
      model: $('active-llm-model').value.trim(),
    };
    saveActiveLlm();
  }
  refreshLlmDisplays();
  show('settings-saved-msg');
  setTimeout(() => hide('settings-saved-msg'), 2000);
};

// ── 設定頁：測試連線 ───────────────────────────────────────────────────
async function testConnection(provider, apiKey, baseUrl, resultElId, btnEl) {
  const resultEl = $(resultElId);
  resultEl.className = 'hint';
  resultEl.textContent = '測試中…';
  btnEl.disabled = true;
  try {
    const resp = await fetch('/api/test-llm-connection', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ provider, api_key: apiKey, base_url: baseUrl }),
    });
    const data = await resp.json();
    resultEl.textContent = data.message;
    resultEl.className = data.ok ? 'success-msg' : 'error';
  } catch (err) {
    resultEl.textContent = `測試失敗：${err.message}`;
    resultEl.className = 'error';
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

fillSettingsForm();
refreshLlmDisplays();

// ── 側欄分頁切換 ─────────────────────────────────────────────────────────
function switchPage(name) {
  document.querySelectorAll('.page').forEach((el) => el.classList.remove('active'));
  document.querySelectorAll('.side-item').forEach((el) => el.classList.remove('active'));
  $('page-' + name).classList.add('active');
  document.querySelector(`.side-item[data-page="${name}"]`).classList.add('active');
  if (name === 'library') loadLibrary();
}

// 側欄「軟體測試」一定要跳回最初的儀表板（選環境／測試類型那頁）——跟
// switchPage('test') 分開一個函式，是因為 switchPage 也被 openEnvironment／
// 「＋建立新環境」等內部流程呼叫，那些情況不能被這裡的 resetAll 蓋掉。
function goToTestHome() {
  switchPage('test');
  resetAll();
}

// ── 水平步驟區塊：展開目前步驟，其餘收合成窄欄 ───────────────────────────
function renderStepper() {
  document.querySelectorAll('.step-dot').forEach((el) => {
    el.classList.toggle('active', Number(el.dataset.step) === currentStep);
  });
  document.querySelectorAll('.step-panel-body').forEach((el) => {
    el.classList.toggle('active', Number(el.dataset.step) === currentStep);
  });
}

function goToStep(n) {
  currentStep = n;
  renderStepper();
}

function maybeGoToStep(n) {
  // 指示器本身就是獨立的按鈕（不再是包住整張卡片的 onclick），點卡片內其他
  // 表單元件不會冒泡到這裡，不用再攔截事件來源。
  if (n < currentStep) goToStep(n);
}

renderStepper();

// ── Step 1：匯入模式切換（上傳檔案 / GitHub / AI 生成）─────────────────────
// 三種模式都只負責把內容整份塞進程式碼框，不再各自挑函式——要測哪個函式，
// 統一在左側「分析程式碼」那一步的下拉選單挑，跟程式碼是怎麼進到編輯框的無關。
let importMode = 'upload';
let ghCurrentFile = null; // { fullName, branch, path }：目前 GitHub 選到的檔案，只用來顯示標籤

function importShowError(msg) {
  $('import-error').textContent = msg;
  $('import-error').classList.toggle('hidden', !msg);
}

function setImportMode(mode) {
  importMode = mode;
  $('btn-mode-upload').classList.toggle('active', mode === 'upload');
  $('btn-mode-github').classList.toggle('active', mode === 'github');
  $('btn-mode-ai').classList.toggle('active', mode === 'ai');
  $('import-upload-panel').classList.toggle('hidden', mode !== 'upload');
  $('import-github-panel').classList.toggle('hidden', mode !== 'github');
  $('import-ai-panel').classList.toggle('hidden', mode !== 'ai');
  importShowError('');
}
$('btn-mode-upload').onclick = () => setImportMode('upload');
$('btn-mode-github').onclick = () => setImportMode('github');
$('btn-mode-ai').onclick = () => setImportMode('ai');

// ── Step 1：上傳檔案 ─────────────────────────────────────────────────────
$('source-file').onchange = async () => {
  const file = $('source-file').files[0];
  if (!file) return;
  importShowError('');
  try {
    const text = await file.text();
    $('import-upload-filename').textContent = file.name;
    setSourceCode(text);
    $('import-filename').textContent = `已載入：${file.name}`;
    toggleImportPopover(false);
  } catch (err) {
    importShowError(`讀取檔案失敗：${err.message}`);
  }
};

// ── Step 1：AI 生成（自然語言 → 程式碼），供應商金鑰統一在左側「設定」頁管理 ──
$('btn-ai-generate').onclick = async () => {
  const description = $('ai-description').value.trim();
  importShowError('');
  if (!description) { importShowError('請輸入描述'); return; }
  const active = getActiveLlm();
  if (!active) {
    importShowError('尚未設定任何 AI 供應商，請先到左側「設定」頁面設定');
    return;
  }

  $('btn-ai-generate').disabled = true;
  $('btn-ai-generate').textContent = '生成中…';
  try {
    const resp = await fetch('/api/generate-code', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ description, llm: buildLlmPayload(active.provider, active.model) }),
    });
    const data = await resp.json();
    if (!resp.ok) throw new Error(data.detail || 'AI 生成失敗');
    // AI 一定只生一個函式（system prompt 就是這樣要求的），不用像上傳／GitHub 那樣
    // 還要挑函式，生完直接進程式碼框。
    setSourceCode(data.source_code);
    $('import-filename').textContent = '已載入：AI 生成的程式碼';
    toggleImportPopover(false);
  } catch (err) {
    importShowError(err.message);
  } finally {
    $('btn-ai-generate').disabled = false;
    $('btn-ai-generate').textContent = '生成程式碼';
  }
};

// ── 側欄帳號：GitHub 登入（跳出視窗走 GitHub 標準 OAuth 授權） ─────────────
let githubToken = '';
let githubUser = null;
let ghRepoMap = {}; // full_name -> { owner, name, default_branch }
let ghOAuthPopup = null;
let ghPopupWatcher = null;

function ghShowDeviceError(msg) {
  $('gh-device-error').textContent = msg;
  $('gh-device-error').classList.toggle('hidden', !msg);
}

async function ghFetch(path) {
  const resp = await fetch(path, { headers: { 'X-GitHub-Token': githubToken } });
  const data = await resp.json();
  if (!resp.ok) throw new Error(typeof data.detail === 'string' ? data.detail : JSON.stringify(data.detail));
  return data;
}

function closeAllAccountPanels() {
  hide('provider-popup');
  hide('gh-connecting-panel');
  hide('account-menu');
}

$('btn-account').onclick = () => {
  const panelId = githubToken ? 'account-menu' : 'provider-popup';
  const willShow = $(panelId).classList.contains('hidden');
  closeAllAccountPanels();
  if (willShow) show(panelId);
};

document.addEventListener('click', (e) => {
  if (e.target.closest('.account-wrap')) return;
  if (ghOAuthPopup && !ghOAuthPopup.closed) return; // 登入視窗開著時，不要因為點外面就把狀態面板關掉
  closeAllAccountPanels();
});

function updateAccountUI() {
  if (githubUser) {
    $('account-avatar').style.backgroundImage = `url(${githubUser.avatar_url})`;
    $('account-avatar').classList.add('avatar-connected');
    $('account-label').textContent = githubUser.login;
  } else {
    $('account-avatar').style.backgroundImage = '';
    $('account-avatar').classList.remove('avatar-connected');
    $('account-label').textContent = '登入';
  }
}

$('btn-choose-github').onclick = () => {
  hide('provider-popup');
  show('gh-connecting-panel');
  ghShowDeviceError('');
  $('gh-device-status').textContent = '等待完成授權…';

  const w = 520, h = 680;
  const left = window.screenX + (window.outerWidth - w) / 2;
  const top = window.screenY + (window.outerHeight - h) / 2;
  ghOAuthPopup = window.open(
    '/api/github/oauth/login', 'gh-oauth-login',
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
      if (!githubToken) {
        $('gh-device-status').textContent = '';
        ghShowDeviceError('登入視窗已關閉，尚未完成授權');
      }
    }
  }, 500);
};

window.addEventListener('message', async (e) => {
  if (e.origin !== window.location.origin) return;
  const msg = e.data || {};
  if (msg.type === 'github-oauth-success') {
    clearInterval(ghPopupWatcher);
    githubToken = msg.token;
    githubUser = msg.user;
    updateAccountUI();
    closeAllAccountPanels();
    hide('gh-not-connected');
    show('gh-browse');
    setImportMode('github');
    await ghLoadRepos();
  } else if (msg.type === 'github-oauth-error') {
    clearInterval(ghPopupWatcher);
    $('gh-device-status').textContent = '';
    ghShowDeviceError(msg.error || '登入失敗');
  }
});

async function ghLoadRepos() {
  importShowError('');
  try {
    const repos = await ghFetch('/api/github/repos');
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

$('btn-gh-disconnect').onclick = () => {
  githubToken = '';
  githubUser = null;
  ghRepoMap = {};
  ghCurrentFile = null;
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
};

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
  importShowError('');
  try {
    const branches = await ghFetch(`/api/github/repos/${repo.owner}/${repo.name}/branches`);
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
  importShowError('');
  try {
    const files = await ghFetch(`/api/github/repos/${repo.owner}/${repo.name}/files?branch=${encodeURIComponent(branch)}`);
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

// 選了檔案就直接把內容整份塞進程式碼框——要測哪個函式，之後在「分析程式碼」
// 那一步的下拉選單挑，這裡不用再另外選一次。
$('gh-file').onchange = async () => {
  const fullName = $('gh-repo').value;
  const branch = $('gh-branch').value;
  const path = $('gh-file').value;
  importShowError('');
  ghCurrentFile = null;
  if (!path) return;
  const repo = ghRepoMap[fullName];
  try {
    const fileData = await ghFetch(
      `/api/github/repos/${repo.owner}/${repo.name}/content?path=${encodeURIComponent(path)}&branch=${encodeURIComponent(branch)}`
    );
    ghCurrentFile = { fullName, branch, path };
    setSourceCode(fileData.content);
    $('import-filename').textContent = `已載入：${fullName}@${branch}:${path}`;
    toggleImportPopover(false);
  } catch (err) {
    importShowError(err.message);
  }
};

// ── Step 1: 分析 ─────────────────────────────────────────────────────────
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
    const resp = await fetch('/api/analyze', {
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

// Step 1：分析成功後，挑選要測試的目標函式（不管程式碼是打字、貼上還是匯入
// 進來的，都是同一份分析結果——上傳／GitHub／AI 生成都只負責把內容塞進編輯框，
// 不再各自挑函式）。挑選在這裡做一次，Step 2 只負責填參數設定。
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

// bounds → 布林限制下拉選單的選項值：[1,1] 固定「是」、[0,0] 固定「否」，其餘（含
// 沒有 bounds）都是「不限制」——跟後端 domain_bounds 的 [1,1]/[0,0] 慣例一一對應。
function boundsToBoolRestrict(bounds) {
  if (bounds && bounds[0] === 1 && bounds[1] === 1) return 'true';
  if (bounds && bounds[0] === 0 && bounds[1] === 0) return 'false';
  return 'any';
}

function renderConfigStep() {
  const fn = analyzeResult.functions[selectedFuncIdx];
  $('step2-target-label').textContent = `測試對象：${fn.signature}`;
  refreshLockedCodeEditor(); // 換函式了，鎖定分頁裡標注的參數名稱要跟著換
  // 程式碼分析只建立變數名稱與型別；合法值域不能由實作反推，因此數值範圍
  // 保持空白，布林限制保持「不限制」，等待需求轉換或使用者手動填寫。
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

$('domain-context').addEventListener('input', saveRequirementDraft);

// ── 參數設定表：型別／最小值／最大值那兩格內容依型別而變 ──────────────────────
// 數字（整數／浮點數）：一般文字輸入框（不是 type=number，不會有瀏覽器原生的
// 上下箭頭），靠 input 事件即時過濾非法字元。
// 布林：兩格合併成一個「是／否／不限制」下拉選單，對應到後端 domain_bounds 的
// [1,1]／[0,0]／（不寫入）。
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

// 過濾數字輸入框的內容：整數只准數字跟開頭的負號，浮點數額外准一個小數點。
function filterNumericInput(el) {
  const isFloat = el.dataset.numtype === 'float';
  let v = el.value.replace(isFloat ? /[^0-9.-]/g : /[^0-9-]/g, '');
  v = v.replace(/(?!^)-/g, ''); // 負號只能在最前面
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

// 一列參數設定——分析自動找到的（nameEditable:false，名稱固定顯示）跟手動
// 新增的（nameEditable:true，名稱是輸入框）共用同一套產生／收集邏輯：
// collectParamState() 只看 .param-type 的 data-param，不管這一列是怎麼來的。
function addParamRow({ name = '', typ = 'int', lo = '', hi = '', boolRestrict = 'any', nameEditable = true, isFreeVar = false } = {}) {
  const tbody = $('param-table').querySelector('tbody');
  const tr = document.createElement('tr');
  tbody.appendChild(tr);
  renderParamRowCells(tr, { name, typ, lo, hi, boolRestrict, nameEditable, isFreeVar });
  if (nameEditable) tr.querySelector('.param-name-input').focus();
  return tr;
}

// 重建整列的 <td>：型別下拉切換時（數字 ↔ 布林）欄位結構不一樣，直接整列重畫
// 比較單純，不用另外處理「拆併儲存格」的 DOM 操作。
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
    // 型別切換時邊界欄位重設為預設值（數字 ↔ 布林的邊界語意不同，沿用舊值沒有意義）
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

// ── Step 2：AI 建議參數型別／範圍 ─────────────────────────────────────────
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
      fetch('/api/suggest-params', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      }),
      fetch('/api/parse-requirements', {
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
    // 既有環境在 AI 轉換完成當下就建立需求＋參數快照，不必等到按下開始測試。
    if (currentEnvId) {
      const snapshot = collectParamState();
      const saveResp = await fetch(`/api/environments/${currentEnvId}/source`, {
        method:'PUT', headers:{'Content-Type':'application/json'},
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

// ── Step 2 → 3 ───────────────────────────────────────────────────────────
$('btn-to-llm').onclick = () => {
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
    return;
  }
  goToStep(3);
};
$('btn-back-config').onclick = () => goToStep(2);

function collectParamState() {
  const domain_types = {};
  const domain_bounds = {};
  document.querySelectorAll('#param-table tbody tr').forEach((row) => {
    const name = row.querySelector('.param-type').dataset.param.trim();
    if (!name) return; // 手動新增但還沒填名稱的空白列，不送出
    const typ = row.querySelector('.param-type').value;
    domain_types[name] = typ;
    if (typ === 'bool') {
      // 「不限制」不寫入 domain_bounds（維持現有「自由隨機」行為）；
      // 「是」／「否」寫入 [1,1]／[0,0]，後端隨機生成、SMT 求解、驗證規則都吃這個慣例。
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

// ── Step 3: 開始生成，供應商金鑰統一在左側「設定」頁管理 ─────────────────
$('btn-generate').onclick = async () => {
  $('generate-error').style.display = 'none';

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
  const fn = analyzeResult.functions[selectedFuncIdx];
  const { domain_types, domain_bounds } = collectParamState();
  const sourceCode = $('source-code').value;
  const domainContext = $('domain-context').value.trim();

  $('btn-generate').disabled = true;
  try {
    // 每個環境都要有真正的持久化紀錄，才有「常駐報告」跟「執行歷程」可看——
    // 第一次送出（還沒有 currentEnvId）就先建立環境；已經有環境的話，原始碼／
    // 設定這次送出時可能又改過，先同步一次（可能因此多出一個新版本）。
    if (!currentEnvId) {
      const envResp = await fetch('/api/environments', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          name: fn.name,
          source_code: sourceCode,
          func_name: fn.name,
          func_signature: fn.signature,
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
      const putResp = await fetch(`/api/environments/${currentEnvId}/source`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          source_code: sourceCode,
          func_name: fn.name,
          func_signature: fn.signature,
          domain_context: domainContext,
          domain_types,
          domain_bounds,
          parsed_requirements: parsedRequirements,
        }),
      });
      const putData = await putResp.json();
      if (!putResp.ok) throw new Error(putData.detail || '更新環境失敗');
    }

    const resp = await fetch(`/api/environments/${currentEnvId}/runs`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        max_iterations: 40,
        llm: buildLlmPayload(active.provider, active.model),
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

// ── Step 4: 進度串流 ─────────────────────────────────────────────────────
// 「詳細記錄」是給想看細節的人用的，預設收合、不影響新手看到的簡單畫面——
// 每一筆從 WebSocket 收到的原始事件都照原樣記一行下去，跟瀏覽器 console 的
// 感覺類似，方便對照時間序、抓問題。
function logToConsole(line) {
  const el = $('progress-console');
  const time = new Date().toLocaleTimeString('zh-TW', { hour12: false });
  el.textContent += `[${time}] ${line}\n`;
  el.scrollTop = el.scrollHeight;
}

function openStream(jobId) {
  $('progress-console').textContent = '';
  $('progress-console-details').open = false;
  const proto = location.protocol === 'https:' ? 'wss' : 'ws';
  ws = new WebSocket(`${proto}://${location.host}/api/jobs/${jobId}/stream`);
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
        iteration:event.payload?.iteration ?? 0,
        payload:event.payload || {},
      });
    } else if (msg.type === 'progress') {
      // iteration/max_iterations 是「修正輪數」（跟後端主迴圈同一顆計數器，
      // 一定 <= max_iterations）；test_case_count 是額外資訊，累計實際跑過幾組
      // 測試（含一開始的隨機測試、單輪內的 true/false 配對），本來就會比
      // max_iterations 多很多，兩者不能混在一起當「第 N 組（上限 M 組）」顯示。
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
        loadResult(jobId);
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

$('btn-cancel').onclick = async () => {
  if (currentJobId) {
    await fetch(`/api/jobs/${currentJobId}`, { method: 'DELETE' }).catch(() => {});
  }
  if (ws) { ws.close(); ws = null; }
  currentJobId = null;
  $('pbar').classList.add('indeterminate');
  $('pbar').style.width = '0%';
  goToStep(3);
};

// ── Step 5: 結果 ─────────────────────────────────────────────────────────
async function loadResult(jobId) {
  const resp = await fetch(`/api/jobs/${jobId}/result`);
  const data = await resp.json();
  if (!resp.ok) {
    showProgressError(data.detail || '取得結果失敗');
    return;
  }
  renderRunData(data.summary, data.raw);
  vizReplay.latestRaw = data.raw;
  $('code-tab-report').classList.remove('hidden');
  const hadRealtimeEvents = vizReplay.mode === 'live' &&
    vizReplay.events.some((event) => event.type === 'obligations_created');
  if (hadRealtimeEvents) {
    // 初次執行期間已經看過真實動畫；結果可用時直接進入正式報告。
    goToStep(5);
    switchCodeTab('report');
  } else {
    // 相容尚未提供 pipeline_event 的舊核心服務。
    loadVizEvents(synthesizeVizEvents(data.raw), 'evidence', true);
    switchCodeTab('locked');
    goToStep(4);
  }
  // 有作用中環境時，常駐報告分頁的執行紀錄選單也要跟著刷新——開始這次執行時
  // 選單裡還是「running」，現在真的跑完了，要讓它換成這次的最終結果（列表裡
  // 要出現這一筆）。refreshRunPicker 內部會再呼叫 loadRunIntoReport 把最新一筆
  // 灌進去，這裡不會形成迴圈：loadRunIntoReport 只會呼叫 renderRunData，
  // renderRunData 本身不會再去刷新選單。
  if (currentEnvId) refreshRunPicker(currentEnvId);
}

// 共用的渲染邏輯：不管是剛跑完的新結果（loadResult）、切換到某次歷史紀錄
// （loadRunIntoReport），還是假資料預覽（loadMockResult），右側 Step 5「結果」
// 面板跟「測試報告」分頁看到的都要是同一份資料，不能各自為政、切歷史紀錄時
// 只有報告分頁的缺口卡片換了、右側統計數字卻還停在舊的那次。
// requirementsList 預設是「目前」的需求（正在編輯中的那份），但看歷史執行
// 紀錄時要改傳那次執行當下實際生效的需求快照——不然舊 run 的追溯結果會被
// 之後才改過的需求文字污染，見 loadRunIntoReport。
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

// ── 測試報告分頁：逐一列出每個 MC/DC 缺口的覆蓋狀態，未覆蓋的可以叫 AI 猜
// 原因；下面再畫一個長條圖，顯示每個缺口總共花了幾輪迭代（不是全域第幾輪，
// 是「這個缺口從開始被嘗試到結束（成功或放棄）總共用掉幾次」）。────────────
// 表格裡一個方向的狀態徽章（可點擊，點下去展開/收合同一列底下的詳情）。
function renderGapCellButton(gap) {
  if (!gap) return '<span class="report-hint" style="margin:0;">—</span>';
  const statusLabel = GAP_STATUS_LABELS[gap.status] || gap.status;
  return (
    `<button type="button" class="gap-cell-btn gap-status-badge ${gap.status}" ` +
    `data-gap-direction="${gap.flip_direction}">${statusLabel}</button>`
  );
}

// 展開列的內容：對應功能需求追溯，加上已覆蓋時滿足的測試案例／未覆蓋時的
// 「AI 建議」按鈕——邏輯跟舊版卡片一模一樣，只是搬進表格的展開列裡。
function renderGapDetailBody(gap, bodyEl, requirementTrace) {
  bodyEl.innerHTML = '';
  const matchedRequirements = requirementTrace.traceByGap[gap.key] || [];
  const trace = document.createElement('div');
  trace.className = 'gap-testcase';
  if (matchedRequirements.length) {
    trace.textContent = '對應功能需求：' + matchedRequirements
      .map((req) => `${req.id}（${req.statement}）`).join('、');
  } else {
    trace.textContent = '需求追溯：未建立（找不到對應的 REQ-FN，屬於需求缺口候選）';
  }
  bodyEl.appendChild(trace);

  if (gap.status === 'covered' && gap.test_case) {
    const tc = document.createElement('div');
    tc.className = 'gap-testcase';
    const parts = Object.entries(gap.test_case).map(
      ([k, v]) => `<code>${escapeHtml(k)}=${escapeHtml(String(v))}</code>`
    );
    tc.innerHTML = '由這組測試案例滿足：' + parts.join(' ');
    bodyEl.appendChild(tc);
  } else {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'btn-text-icon';
    btn.style.marginTop = '8px';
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

  // iteration_details 裡的 "gap" 記的是條件 ID（一輪迭代通常會同時處理該條件
  // 的 True→False 跟 False→True 兩個方向），所以計數以條件 ID 為單位，
  // 兩個方向的缺口圖表上會共用同一個數字。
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

  // 依 condition_id 分組：同一個條件的 T2F／F2T 兩個方向收在同一列的兩欄，
  // 而不是像卡片版那樣拆成兩張獨立卡片各自重複一次條件式。
  const byCondition = new Map();
  gaps.forEach((gap) => {
    const condId = gap.condition_id || gap.key;
    if (!byCondition.has(condId)) {
      byCondition.set(condId, { expr: gap.condition_expr || condId, dirs: {} });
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
      `<td>${renderGapCellButton(group.dirs.T2F)}</td>` +
      `<td>${renderGapCellButton(group.dirs.F2T)}</td>`;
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
        renderGapDetailBody(gap, detailRow.querySelector('.gap-detail-body'), requirementTrace);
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
    err.style.marginTop = '8px';
    err.textContent = '尚未設定任何 AI 供應商，請先到左側「設定」頁面設定';
    cardEl.appendChild(err);
    return;
  }
  const fn = analyzeResult.functions[selectedFuncIdx];
  btn.disabled = true;
  const original = btn.innerHTML;
  btn.textContent = '分析中…';
  try {
    const resp = await fetch('/api/explain-gap', {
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
    errEl.style.marginTop = '8px';
    errEl.textContent = err.message;
    cardEl.appendChild(errEl);
    btn.disabled = false;
    btn.innerHTML = original;
  }
}

// ── 測試模型：不呼叫任何 API，直接產生一組假資料展示介面 ─────────────────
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
  $('code-tab-report').classList.remove('hidden');
  switchCodeTab('locked');
  goToStep(4);
  // 假資料預覽不對應任何真的環境／執行紀錄，不用（也不能）刷新常駐報告分頁的
  // 執行紀錄選單。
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
  // 沒有原始碼可以回填（例如環境載入失敗）時，直接重新開始比較安全
  if (!analyzeResult) {
    resetAll();
    return;
  }
  goToStep(3);
};
$('btn-restart').onclick = resetAll;

function resetAll() {
  currentJobId = null;
  currentRunId = null;
  currentEnvId = null;
  vizReplay.latestRaw = null;
  loadVizEvents([], 'idle');
  $('btn-replay-report-run').disabled = true;
  analyzeResult = null;
  lockedSourceCode = null;
  $('code-tab-locked').classList.add('hidden');
  $('code-tab-versions').classList.add('hidden');
  $('code-tab-report').classList.add('hidden');
  $('report-content').innerHTML = '';
  switchCodeTab('edit');
  $('step1-func-picker').classList.add('hidden');
  lockedHighlightRange = null;
  $('func-highlight-locked').innerHTML = '';
  if (ws) { ws.close(); ws = null; }
  goToStep(1);
  showTestEntryScreen();
  $('pbar').classList.add('indeterminate');
  $('pbar').style.width = '0%';
  $('import-upload-filename').textContent = '';
  $('import-filename').textContent = '';
}

// ── 共用小工具 ───────────────────────────────────────────────────────────
function statusBadge(status) {
  const label = { queued: '排隊中', running: '執行中', succeeded: '已完成', failed: '失敗', cancelled: '已取消' }[status] || status;
  return `<span class="status-badge status-${status}">${label}</span>`;
}

function fmtTime(iso) {
  if (!iso) return '—';
  const d = new Date(iso);
  return d.toLocaleString('zh-TW', { hour12: false });
}

// ── 程式庫：列環境（不是原始 job），每個環境附最新一次執行的狀態／覆蓋率 ──────
async function loadLibrary() {
  const tbody = $('library-table').querySelector('tbody');
  tbody.innerHTML = '<tr class="empty-row"><td colspan="6">載入中…</td></tr>';
  try {
    const resp = await fetch('/api/environments');
    const envs = await resp.json();
    if (!resp.ok) throw new Error(envs.detail || '載入失敗');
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
      await fetch(`/api/environments/${env.id}`, { method: 'DELETE' });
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

// 目前只有 MC/DC 一種測試類型，固定帶入 API 請求，不再顯示選擇 UI。
const selectedTestType = 'mcdc';

// 「程式碼來源」四按鈕／環境選擇器互斥顯示同一塊版面（右上），切換時用淡入＋
// 輕微位移的動畫（跟步驟卡片的 stepCardIn 同手法）。重新加同一個動畫 class 前
// 要先移除再強制 reflow（讀一次 offsetWidth），不然瀏覽器會判斷「class 沒變」
// 而不重播動畫。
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

function showTestEntryScreen() {
  $('test-entry-screen').classList.remove('hidden');
  $('test-layout').classList.add('hidden');
  document.querySelectorAll('.entry-left .entry-tile').forEach((b) => b.classList.remove('active'));
  $('btn-landing-new').classList.add('active'); // 預設就是顯示「程式碼來源」四按鈕，這裡跟著標成選取狀態
  showEntryRightTopView('source');
}

function enterTestFlow() {
  $('test-entry-screen').classList.add('hidden');
  $('test-layout').classList.remove('hidden');

  // 版本／報告分頁選完環境（或開始建立新環境）就要看得到，不用等真的送出第一次
  // 測試——currentEnvId 這時如果還是 null（剛選「建立新環境」／來源按鈕，環境
  // 還沒真的建立），分頁本身先出現、內容用提示文字頂著；已經有 currentEnvId
  // （從程式庫開啟既有環境）的話，接下來 openEnvironment 會呼叫
  // showPersistentReportForEnv 填入真正的資料，這裡先不覆蓋。
  $('code-tab-versions').classList.remove('hidden');
  $('code-tab-report').classList.remove('hidden');
  if (!currentEnvId) {
    $('versions-timeline').innerHTML = '<div class="report-hint" style="margin:0;">建立環境並執行第一次測試後，這裡會顯示程式碼的版本歷程。</div>';
    $('versions-diff-area').innerHTML = '';
    $('report-run-picker').innerHTML = '';
    $('coverage-trend-chart').innerHTML = '';
    $('report-content').innerHTML = '<div class="report-hint" style="margin:0;">建立環境並執行第一次測試後，這裡會顯示測試報告。</div>';
  }
}

// 「建立新環境」現在只是切換右上角要看哪一種選項（跟「選擇已有環境」對稱），
// 不會自己直接跳進編輯器——真正進去是點了下面「程式碼來源」四個按鈕其中一個
// （或既有環境那邊按「開啟」）才算數。
$('btn-landing-new').onclick = () => {
  document.querySelectorAll('.entry-left .entry-tile').forEach((b) => b.classList.remove('active'));
  $('btn-landing-new').classList.add('active');
  showEntryRightTopView('source');
};

// 「程式碼來源」四個按鈕：跟左邊「建立新環境」殊途同歸，都是進到編輯器＋新環境
// 流程，差別只在直接幫使用者把匯入懸浮框開到對應的分頁（上傳／GitHub／AI），
// 「空白」則單純進編輯器、留給使用者自己貼／打程式碼——重用既有的
// setImportMode／toggleImportPopover，不用另外寫一套匯入邏輯。
// 一定要 stopPropagation：這幾個按鈕不在懸浮框或它的開關按鈕裡面，同一次點擊
// 冒泡到 document 時，「點外面關閉懸浮框」的全域監聽會誤判成「點了外面」，
// 把剛打開的懸浮框立刻關掉。
function openImportFromEntry(e, mode) {
  e.stopPropagation();
  currentEnvId = null;
  enterTestFlow();
  setImportMode(mode);
  toggleImportPopover(true);
}
$('btn-entry-upload').onclick = (e) => openImportFromEntry(e, 'upload');
$('btn-entry-github').onclick = (e) => openImportFromEntry(e, 'github');
$('btn-entry-ai').onclick = (e) => openImportFromEntry(e, 'ai');
$('btn-entry-blank').onclick = () => {
  currentEnvId = null;
  enterTestFlow();
};

$('btn-landing-existing').onclick = async () => {
  document.querySelectorAll('.entry-left .entry-tile').forEach((b) => b.classList.remove('active'));
  $('btn-landing-existing').classList.add('active');
  showEntryRightTopView('picker');
  hide('env-picker-error');
  const sel = $('env-picker-select');
  sel.innerHTML = '<option value="">載入中…</option>';
  try {
    const resp = await fetch('/api/environments');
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

// 只有載入既有環境時，才直接用紀錄建立參數列。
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
    const resp = await fetch(`/api/environments/${envId}`);
    const env = await resp.json();
    if (!resp.ok) throw new Error(env.detail || '載入環境失敗');

    currentEnvId = env.id;
    setSourceCode(env.source_code);
    enterTestFlow();

    const analyzeResp = await fetch('/api/analyze', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ source_code: env.source_code }),
    });
    const analyzed = await analyzeResp.json();
    if (!analyzeResp.ok) throw new Error(analyzed.detail || '分析失敗');

    analyzeResult = analyzed;
    selectedFuncIdx = Math.max(0, analyzed.functions.findIndex((f) => f.name === env.func_name));
    lockCurrentSourceCode(env.source_code);
    renderStep1FuncPicker();
    renderConfigStep();
    applyEnvironmentConfigToParamTable(env);
    highlightLockedFunction(analyzeResult.functions[selectedFuncIdx].name);

    await showPersistentReportForEnv(env.id);
    goToStep(2);
  } catch (err) {
    alert(err.message);
  }
}

// ── 版本分頁：git-log 風格的時間軸，點一個版本看它跟上一版的差異 ──────────────
let currentEnvVersions = [];

async function refreshVersionsTab(envId) {
  $('code-tab-versions').classList.remove('hidden');
  try {
    const resp = await fetch(`/api/environments/${envId}/versions`);
    const versions = await resp.json();
    if (!resp.ok) throw new Error(versions.detail || '載入版本失敗');
    currentEnvVersions = versions;
    renderVersionsTimeline(versions);
  } catch (err) {
    $('versions-timeline').innerHTML = `<div class="report-hint">${escapeHtml(err.message)}</div>`;
  }
}

function renderVersionsTimeline(versions) {
  // versions 是時間正序（storage.list_versions ORDER BY created_at ASC）；
  // git log 習慣新的在上面，畫的時候反過來。
  const container = $('versions-timeline');
  const ticks = $('versions-rail-ticks');
  container.innerHTML = '';
  ticks.innerHTML = '';
  const ordered = versions.slice().reverse();
  ordered.forEach((v, displayIdx) => {
    const realIdx = versions.length - 1 - displayIdx; // 對回 versions 原本的時間正序索引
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
        <div class="hint" style="margin:2px 0 0;">${fmtTime(v.created_at)}</div>
      </div>
    `;
    row.onclick = () => showVersionDiff(realIdx);
    container.appendChild(row);
    // 收合時只顯示一排細灰線（每版一條），HEAD 那條用 brand color 標出。
    const tick = document.createElement('div');
    tick.className = 'versions-rail-tick' + (isHead ? ' tick-head' : '');
    ticks.appendChild(tick);
  });
  resetVersionRowScale();
  if (versions.length) showVersionDiff(versions.length - 1);
}

// 被選中的版本平常就比其他略大（1.05 倍）；游標懸停在時間軸上時另外疊加
// 「離游標近的那一筆放大」的錶盤效果（見 attachVersionsRailMagnify）。
// 放大倍率刻意壓低（ACTIVE_BASE + MAX_BOOST 疊加最高約 1.2 倍）——面板拿掉
// 白底框之後改用 overflow-y:auto／overflow-x:visible，放太大還是會被自己的
// 捲動邊界裁掉，寧可放大幅度保守一點也不要選中的那筆被切掉看不到。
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
  const RADIUS = 60; // 游標超過這個距離（px）就不再放大
  const MAX_BOOST = 0.14; // 貼著游標的那一筆最多再放大 14%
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

async function showVersionDiff(idx) {
  document.querySelectorAll('.version-row').forEach((el) => {
    el.classList.toggle('active', Number(el.dataset.versionIdx) === idx);
  });
  resetVersionRowScale();
  const out = $('versions-diff-area');
  if (idx <= 0) {
    out.innerHTML = '<div class="report-hint" style="margin:0;">這是最早的版本，沒有更早的版本可以比較。</div>';
    return;
  }
  out.innerHTML = '<div class="report-hint" style="margin:0;">載入中…</div>';
  try {
    const from = currentEnvVersions[idx - 1].id;
    const to = currentEnvVersions[idx].id;
    const resp = await fetch(`/api/environments/${currentEnvId}/diff?from=${from}&to=${to}`);
    const data = await resp.json();
    if (!resp.ok) throw new Error(data.detail || '比較失敗');
    out.innerHTML = renderDiffHtml(data.diff);
  } catch (err) {
    out.innerHTML = `<div class="report-hint" style="margin:0;">載入失敗：${escapeHtml(err.message)}</div>`;
  }
}

// unified diff 文字（difflib.unified_diff 產出，見 storage.diff_versions）逐行還原成
// 跟「原始碼」分頁同一套排版：行號欄＋highlightPython() 語法上色，額外疊一層
// +開頭綠底、-開頭紅底（marker 字元獨立一欄，不混進程式碼內容裡上色）。
// '---'/'+++' 檔頭沒有實質內容，略過不顯示；'@@...@@' hunk 標頭拿來推算行號、
// 用弱化的分隔列標出區塊。
function renderDiffHtml(diffText) {
  if (!diffText) {
    return '<div class="report-hint" style="margin:0;">（跟上一版完全相同）</div>';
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

// ── 常駐報告分頁：不用等剛跑完，只要環境開著就能看任何一次執行紀錄的報告 ──────
async function showPersistentReportForEnv(envId) {
  $('code-tab-report').classList.remove('hidden');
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
  selectedReportRun = run || null;
  if (!run) {
    btn.textContent = '重播生成過程';
    btn.disabled = true;
    return;
  }
  if (run.status === 'running' || run.status === 'queued') {
    btn.textContent = '查看生成測試';
    btn.disabled = !run.ifl_job_id;
  } else {
    btn.textContent = '重播生成測試';
    btn.disabled = !raw;
  }
}

async function refreshRunPicker(envId) {
  let runs = [];
  try {
    const resp = await fetch(`/api/environments/${envId}/runs`);
    runs = await resp.json();
    if (!resp.ok) throw new Error(runs.detail || '載入執行紀錄失敗');
  } catch (err) {
    $('report-content').innerHTML = `<div class="report-hint">${escapeHtml(err.message)}</div>`;
    return;
  }
  currentEnvRuns = runs;
  renderReportRunPicker(runs);
  renderCoverageTrendChart(runs);
  if (runs.length) {
    await loadRunIntoReport(runs[0].id); // list_runs 依 created_at 遞減排序，第一筆就是最新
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
    // 附上這次執行當時測的是哪個版本（短 hash），跟「版本」分頁的 git-log
    // 用同一種標示法，這樣程式碼改過之後才看得出哪次執行對應哪個版本。
    const versionLabel = r.version_hash ? `版本 ${r.version_hash.slice(0, 8)}` : '';
    opt.textContent = `${fmtTime(r.created_at)} · ${runStatusLabel(r.status)} · ${cov}` +
      (versionLabel ? ` · ${versionLabel}` : '');
    sel.appendChild(opt);
  });
  sel.onchange = () => loadRunIntoReport(sel.value);
}

// 這次執行當下實際生效的需求快照（不是「現在」正在編輯的那份）——沒有
// requirement_version_id（舊資料、這次遷移之前建立的 run）或查詢失敗時，
// 退回目前的 parsedRequirements，至少不會整個報告頁面掛掉。
async function getRequirementsForRun(run) {
  if (!run.requirement_version_id) return parsedRequirements;
  try {
    const resp = await fetch(
      `/api/environments/${run.env_id}/requirement-versions/${run.requirement_version_id}`
    );
    if (!resp.ok) return parsedRequirements;
    const data = await resp.json();
    return data.requirements || parsedRequirements;
  } catch (err) {
    return parsedRequirements;
  }
}

async function loadRunIntoReport(runId) {
  currentRunId = runId;
  $('report-run-picker').value = runId;
  renderCoverageTrendChart(currentEnvRuns); // 重畫以更新選中點的樣式
  try {
    const resp = await fetch(`/api/runs/${runId}`);
    const data = await resp.json();
    if (!resp.ok) {
      $('report-content').innerHTML = `<div class="report-hint">${escapeHtml(data.detail || '這次執行還沒有結果')}</div>`;
      return;
    }
    configureRunVisualizationButton(data.run, data.raw);
    if (!data.raw) {
      $('report-content').innerHTML = data.run.status === 'running' || data.run.status === 'queued'
        ? '<div class="report-hint">這次測試仍在執行。按「查看生成測試」可回到即時生成畫面。</div>'
        : `<div class="report-hint">這次測試沒有可用的最終結果（${escapeHtml(data.run.status)}）。</div>`;
      return;
    }
    // 切換到某次歷史紀錄時，右側 Step 5「結果」面板要跟著換成同一份資料，不能
    // 只有這裡的缺口卡片換了、右側統計數字／測試案例表還停在最後一次剛跑完的。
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

// ── 覆蓋率趨勢折線圖：單一序列（這個環境的歷次執行覆蓋率），不需要圖例，用
// brand color 畫線＋資料點；點擊資料點＝切換到那次執行紀錄（跟下拉選單同步）。
// 只有「有覆蓋率數字」的執行（成功且已存檔）才畫進趨勢線；執行中／失敗／取消
// 的沒有覆蓋率可畫，還是看得到在下拉選單裡，只是不進這條線。
function renderCoverageTrendChart(runs) {
  const container = $('coverage-trend-chart');
  const points = runs.filter((r) => r.coverage_pct != null).slice().reverse(); // 舊→新，時間往右

  if (points.length < 2) {
    container.innerHTML = '<div class="report-hint" style="margin:0 0 12px;">至少需要兩次有覆蓋率的執行紀錄才能畫出趨勢線。</div>';
    return;
  }

  const W = Math.max(320, container.clientWidth || 560);
  const H = 150;
  const padL = 34, padR = 14, padT = 14, padB = 22;
  const plotW = W - padL - padR;
  const plotH = H - padT - padB;
  const xFor = (i) => padL + (points.length === 1 ? plotW / 2 : (plotW * i) / (points.length - 1));
  const yFor = (v) => padT + plotH - (plotH * v) / 100;

  const gridLines = [0, 25, 50, 75, 100].map((v) => `
    <line x1="${padL}" y1="${yFor(v)}" x2="${W - padR}" y2="${yFor(v)}" stroke="#e2e8f0" stroke-width="1" stroke-dasharray="2,3"/>
    <text x="${padL - 8}" y="${yFor(v) + 3}" font-size="10" fill="#94a3b8" text-anchor="end">${v}%</text>
  `).join('');

  const linePoints = points.map((p, i) => `${xFor(i)},${yFor(p.coverage_pct)}`).join(' ');

  const dots = points.map((p, i) => {
    const isSelected = p.id === currentRunId;
    return `
      <circle cx="${xFor(i)}" cy="${yFor(p.coverage_pct)}" r="${isSelected ? 6 : 4}"
        style="fill:${isSelected ? '#fff' : 'var(--brand)'}; stroke:var(--brand); stroke-width:2;"/>
      <circle class="trend-dot-hit" data-run-id="${p.id}" data-idx="${i}"
        cx="${xFor(i)}" cy="${yFor(p.coverage_pct)}" r="12" fill="transparent"/>
    `;
  }).join('');

  container.innerHTML = `
    <svg viewBox="0 0 ${W} ${H}" width="100%" height="${H}">
      ${gridLines}
      <polyline points="${linePoints}" fill="none" style="stroke:var(--brand); stroke-width:2; stroke-linecap:round; stroke-linejoin:round;"/>
      ${dots}
    </svg>
    <div id="trend-tooltip" class="hint" style="margin:2px 0 12px; min-height:15px;"></div>
  `;

  container.querySelectorAll('.trend-dot-hit').forEach((el) => {
    el.addEventListener('click', () => loadRunIntoReport(el.dataset.runId));
    el.addEventListener('mouseenter', () => {
      const p = points[Number(el.dataset.idx)];
      $('trend-tooltip').textContent = `${fmtTime(p.created_at)} · ${p.coverage_pct}%`;
    });
    el.addEventListener('mouseleave', () => { $('trend-tooltip').textContent = ''; });
  });
}

// 圖表寬度是用 container.clientWidth 即時量出來的（見上方），但「測試報告」
// 分頁剛載入資料時，這個分頁往往還不是使用中的分頁（.hidden 底下 clientWidth
// 量到 0，退回硬寫的 560px 預設值）；等使用者切過去或點了圖上的點觸發重畫，
// 才會量到容器真正的寬度，畫面上就變成「突然變寬」。用 ResizeObserver 盯著
// 容器本身的實際尺寸變化（從 0 變成可見時的寬度、或視窗被拉動），一變就直接
// 重畫，寬度永遠跟容器當下的真實可見尺寸一致，不會有這種切分頁才跳一次的落差。
new ResizeObserver(() => {
  if (currentEnvRuns.length) renderCoverageTrendChart(currentEnvRuns);
}).observe($('coverage-trend-chart'));

