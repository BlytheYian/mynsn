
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
    // 測試案例（兔子）：依輸入值辨識同一個案例；lines＝實際執行經過的行，covered＝它促成覆蓋的缺口
    tests:[], lastTestKey:null, roundStartSeq:null,
    // 變異回饋生成的候選案例（另一種顏色的兔子）：status running／kept（殺死，留下）／missed（沒殺死，被狙擊）
    lbTests:[],
    llmAttempt:null, retryReason:null, maskPatch:null,
    loopB: { mutants:{}, order:[], activeMutantId:null, started:false, activeStage:null, candidatesFeed:[], touchedConditionIds:[] } };
}

const vizReplay = { events:[], cursor:-1, state:initialVizState(), playing:false, speed:1,
  timer:null, liveTimer:null, pendingDoneJobId:null,
  mode:'idle', followLive:true, latestRaw:null, autoAdvance:false };

function cloneVizState(state) {
  return { ...state, obligations:{...state.obligations},
    instrumentedProbes:[...state.instrumentedProbes],
    tests:(state.tests || []).map((t) => ({ ...t, covered:[...t.covered], roles:{...t.roles}, testIds:[...t.testIds], kills:[...(t.kills || [])] })),
    lbTests:(state.lbTests || []).map((t) => ({ ...t, kills:[...t.kills] })),
    loopB: { ...state.loopB, mutants:{...state.loopB.mutants}, order:[...state.loopB.order],
      candidatesFeed:[...state.loopB.candidatesFeed],
      touchedConditionIds:[...state.loopB.touchedConditionIds] } };
}

function vizTestKey(inputs) {
  if (!inputs || typeof inputs !== 'object') return null;
  const clean = Object.keys(inputs).filter((k) => !k.startsWith('_')).sort();
  return clean.length ? JSON.stringify(clean.map((k) => [k, inputs[k]])) : null;
}

// MC/DC 的一對案例：目標條件一個 True 一個 False，判斷結果也跟著不同；其他條件差異最少的那對。沒有逐條件紀錄就回傳 null
function findIndependencePair(tests, cid, mustInclude) {
  const rows = tests.map((t) => {
    const c = t.conds && t.conds.find((x) => x.condition_id === cid);
    return c && c.decision != null ? { t, c } : null;
  }).filter(Boolean);
  let best = null;
  for (let i = 0; i < rows.length; i++) {
    for (let j = i + 1; j < rows.length; j++) {
      const a = rows[i], b = rows[j];
      if (a.c.value === b.c.value || a.c.decision === b.c.decision) continue;
      if (mustInclude && !mustInclude.includes(a.t) && !mustInclude.includes(b.t)) continue;
      const diff = a.t.conds.filter((x) => {
        const y = b.t.conds.find((z) => z.condition_id === x.condition_id);
        return x.condition_id !== cid && (!y || y.value !== x.value);
      }).length;
      // 條件值一樣的案例可能不只一個：差異相同時，優先這輪生成的（不在這輪的每個加 0.5）
      const score = diff + (mustInclude ? [a.t, b.t].filter((t) => !mustInclude.includes(t)).length * 0.5 : 0);
      if (!best || score < best.score) best = { score, pair:[a.t, b.t] };
    }
  }
  return best ? best.pair : null;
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
    next.roundStartSeq = next.lastSequence; // 這一輪從這裡開始：之後跑的案例（LLM＋Z3 合成的一對）一起算這輪的功勞
    if (next.obligations[p.obligation_id]) next.obligations[p.obligation_id] = {...next.obligations[p.obligation_id], status:'active'};
    next.llmAttempt = null; next.retryReason = null; next.maskPatch = null;
  }
  if (event.type === 'candidate_generated') {
    next.llmAttempt = null;
    const key = vizTestKey(p.inputs);
    if (key && !next.tests.some((t) => t.key === key)) {
      next.tests.push({ key, inputs:p.inputs, target:next.activeObligationId, lines:null, covered:[], roles:{}, testIds:[],
        source:'llm', born:next.lastSequence, ranAt:null });
    }
    if (key) next.lastTestKey = key;
  }
  if (event.type === 'test_executed') {
    next.executedLines = Array.isArray(p.executed_lines) ? p.executed_lines : [];
    next.activeTestId = p.test_id || null;
    const key = vizTestKey(p.inputs);
    if (key && !next.loopB.started) {
      let t = next.tests.find((x) => x.key === key);
      if (!t) {
        // 沒有先出現「生成候選」就直接執行的：處理缺口時是 Z3 合成的對照案例（鏡像兔子）；開頭的是隨機種子（灰兔子）
        t = { key, inputs:p.inputs, target:next.activeObligationId, lines:null, covered:[], roles:{}, testIds:[],
          source: next.roundStartSeq != null ? 'synth' : 'random', born:next.lastSequence, ranAt:null };
        next.tests.push(t);
        // Z3 對照案例＝把這一輪 LLM 案例複製一份、只改目標條件的變數：畫面上從那一隻分裂出來
        if (t.source === 'synth') {
          const parent = [...next.tests].reverse()
            .find((x) => x !== t && x.source === 'llm' && x.born >= next.roundStartSeq);
          if (parent) t.parentKey = parent.key;
        }
      }
      if (p.test_id && !t.testIds.includes(p.test_id)) t.testIds.push(p.test_id);
      // 只記第一次執行：生成結束後引擎會把整套測試重跑一次回歸，那時兔子不用再跳一圈
      if (t.ranAt == null) {
        t.lines = next.executedLines;
        t.conds = Array.isArray(p.conditions) && p.conditions.length ? p.conditions : null; // 實際求值的條件（含 True/False）
        t.ranAt = next.lastSequence;
      }
      next.lastTestKey = key;
    }
    if (key && next.loopB.started) {
      const tid = String(p.test_id || '');
      const mid = p.mutant_id || next.loopB.activeMutantId;
      if (tid.startsWith('C')) {
        // LLM 為這個變異生成的候選：新出生一隻
        next.lbTests.push({ key:`lb|${mid}|${tid}`, inputs:p.inputs, lines:next.executedLines,
          conds: Array.isArray(p.conditions) && p.conditions.length ? p.conditions : null,
          mutantId:mid, cid:next.loopB.mutants[mid]?.condition_id || null, candidateId:tid.slice(1),
          source:'loopb', status:'running', born:next.lastSequence, ranAt:next.lastSequence, resolvedAt:null, kills:[] });
      } else {
        // 用既有測試檢查這個變異：依序點名（照輸入值認是哪隻兔子）
        next.loopB = { ...next.loopB, checkKey:key, checkSeq:next.lastSequence };
      }
    }
  }
  if (event.type === 'obligation_resolved' && next.obligations[p.obligation_id]) {
    next.obligations[p.obligation_id] = {...next.obligations[p.obligation_id], status:p.status, test_case:p.test_case || null};
    if (p.status === 'covered') {
      // 每個方向只記一隻：F2T＝這個條件為 True 的那筆（坐右邊）、T2F＝為 False 的那筆（坐左邊），一個條件旁剛好一對
      const ob = next.obligations[p.obligation_id];
      const cid = ob.condition_id;
      const wantTrue = ob.direction === 'F2T';
      const ran = next.tests.filter((x) => x.ranAt != null);
      const round = next.roundStartSeq != null && !next.loopB.started ? ran.filter((x) => x.ranAt > next.roundStartSeq) : [];
      // 1. 引擎事件帶的佐證案例（引擎在配對成立當下記錄，一定是已經跑過的案例）
      let pick = p.test_id ? ran.find((x) => x.testIds.includes(p.test_id)) : null;
      if (!pick) {
        // 2. 用逐條件紀錄找配對；另一個方向已經有人坐了，就找能跟牠成對的那一筆
        const partner = ran.find((x) => x.covered.includes(`${cid}_${wantTrue ? 'T2F' : 'F2T'}`));
        const pair = findIndependencePair(ran, cid, partner ? [partner] : round.length ? round : null);
        if (pair) {
          pick = pair.find((x) => x !== partner && x.conds.find((c) => c.condition_id === cid).value === wantTrue) || null;
        }
      }
      if (!pick) {
        // 3. 沒有逐條件紀錄（即時執行中、舊版引擎）：這輪裡 LLM 案例算 True 側、Z3 合成的算 False 側；再不行就剛執行的那一筆
        const pool = round.length ? round : ran.filter((x) => x.key === next.lastTestKey);
        pick = pool.find((x) => (x.source === 'synth') !== wantTrue) || pool[pool.length - 1] || null;
      }
      if (pick) {
        if (!pick.covered.includes(p.obligation_id)) pick.covered.push(p.obligation_id);
        pick.roles[cid] = wantTrue ? 'T' : 'F';
      }
      // 場上只留「最近一次有配對成功的那一輪」的兔子：記下這個缺口是哪一輪配到的（同一缺口重複回報不改）
      if (ob.coveredRound == null) {
        next.obligations[p.obligation_id] = { ...next.obligations[p.obligation_id], coveredRound: next.roundStartSeq ?? 0 };
        next.lastPairRound = next.roundStartSeq ?? 0;
      }
    }
  }
  if (event.type === 'smt_retry') { next.retryReason = p.reason || null; next.maskPatch = null; }
  if (event.type === 'mask_patch_progress') { next.maskPatch = {...p}; next.retryReason = null; }
  if (event.type === 'llm_attempt') { next.llmAttempt = {...p}; }
  if (event.type === 'coverage_updated') {
    next.pairCheckSeq = next.lastSequence; // 這一輪的配對結果已確認：之前跑過但沒配到的兔子可以離場了
    next.rawCoverage = Number(p.raw || 0);
    next.feasibleCoverage = Number(p.feasible || 0);
  }
  if (event.type === 'run_completed') { next.runStatus='completed'; next.activeLayer=null; next.stage='completed'; }
  if (event.type === 'run_failed') { next.runStatus='failed'; next.activeLayer=null; next.stage='failed'; }
  if (LOOP_B_EVENT_TYPES.has(event.type)) next.loopB = applyLoopBEvent(next.loopB, event.type, p);
  // 變異的裂痕特效要知道「哪一步開始、哪一步結束、結果是什麼」
  if (['mutant_selected', 'mutant_skipped', 'mutant_resolved'].includes(event.type) && next.loopB.mutants[p.mutant_id]) {
    const m = next.loopB.mutants[p.mutant_id];
    if (event.type === 'mutant_selected') m.selectedSeq = next.lastSequence;
    else {
      m.endSeq = next.lastSequence;
      m.outcome = event.type === 'mutant_resolved'
        ? (p.status === 'KILLED' ? 'killed' : p.status === 'NOT_APPLICABLE' ? 'skipped' : 'survived')
        : (p.reason === 'BASELINE_ALREADY_KILLS_GUIDANCE_MUTANT' ? 'killed' : 'skipped'); // 既有測試殺死的也演殺死
    }
  }
  if (event.type === 'mutation_candidate_evaluated') {
    const t = next.lbTests.find((x) => x.mutantId === p.mutant_id && x.candidateId === p.candidate_id && x.status === 'running');
    if (t) {
      t.status = p.accepted_to_suite ? 'kept' : 'missed';
      t.resolvedAt = next.lastSequence;
      if (p.accepted_to_suite) t.kills = [p.mutant_id];
    }
  }
  if (event.type === 'mutant_skipped' && p.reason === 'BASELINE_ALREADY_KILLS_GUIDANCE_MUTANT') {
    // 既有測試照順序跑、殺死就停：最後點到名的那一隻就是殺手
    const t = next.tests.find((x) => x.key === next.loopB.checkKey);
    if (t && !t.kills.includes(p.mutant_id)) { t.kills.push(p.mutant_id); t.killSeq = next.lastSequence; }
  }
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
  renderCellProbes(state);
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
    (state.runStatus === 'completed' ? '測試生成完成' : '');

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
  // 觀測點數量不放矩陣標題列（統計一律靠右），改接在「測試對象」紅字提示後面
  $('viz-probe-count').textContent = '';
  if (state.stage === 'instrumentation' && state.instrumentationTotal) {
    subStatus = `插入條件觀測點 ${state.instrumented} / ${state.instrumentationTotal}`;
  }
  // 矩陣標題旁只留輪數；當下的步驟細節（LLM 第幾次嘗試…）顯示在「測試對象」右邊的紅字提示
  $('viz-current-sub').textContent = state.stage === 'instrumentation' ? '' : `第 ${state.iteration} 輪`;
  vizStepDetail = subStatus;
  updateCellHint();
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
  updateMutantTint(state);
  updateMutantCracks(state);
  updateLiveFocusHighlight(computeLiveFocusConditionId(state));
  renderLoopBPanel(state.loopB);

  // 進度條落在哪個階段就顯示哪一頁：往前進到變異階段換到變異回饋，往回拖回生成階段換回生成頁
  if (state.loopB.started && currentStep === 4) {
    goToStep(4.5);
  } else if (!state.loopB.started && currentStep === 4.5) {
    goToStep(4);
  }
  renderReplayControls();
}

// 處理變異時細胞換一個底色（每個變異固定一色，重播、拖動都一樣；相鄰的變異不會同色）
var MUTANT_COLORS = ['#f2d6bb', '#ece0b4', '#d3e3bf', '#bfdfd2', '#bcd9e3', '#c6cfea', '#d8cbe6'];
function runningMutant(state) {
  const lb = state?.loopB;
  const m = lb?.activeMutantId ? lb.mutants[lb.activeMutantId] : null;
  // 選中後到結束（mutant_resolved／skipped）之前都算處理中；舊紀錄沒有這兩個欄位時退回看狀態
  if (!m) return null;
  if (m.selectedSeq != null) return m.endSeq == null ? m : null;
  return m.status === 'running' ? m : null;
}
function updateMutantTint(state) {
  const field = $('cell-field');
  const m = runningMutant(state);
  field.classList.toggle('has-mutant', !!m);
  if (!m) return;
  const offset = Math.floor(cellSeed(selectedFunctionName() || 'f')() * MUTANT_COLORS.length);
  const idx = Math.max(0, state.loopB.order.indexOf(m.mutant_id));
  field.style.setProperty('--mutant-color', MUTANT_COLORS[(offset + idx) % MUTANT_COLORS.length]);
}

// 變異的裂痕：從被改的條件標記放射出不規則的反色裂痕。
// 殺死 → 裂痕拓寬蓋滿整個細胞後消失（顏色換回）；沒殺死 → 裂痕收回成一個點，留到最後；略過 → 淡掉
var crackLastSeq = 0;
function fieldPct(v, size, cq) {
  // 標記位置字串（例如 42% 或 calc(50% + 12cqmin)）換成框的百分比
  const p = /(-?[\d.]+)%/.exec(v || '');
  let px = p ? (parseFloat(p[1]) / 100) * size : 0;
  for (const m of String(v || '').matchAll(/([+-])\s*(-?[\d.]+)cqmin/g)) px += (m[1] === '-' ? -1 : 1) * parseFloat(m[2]) * cq;
  return size ? (px / size) * 100 : 50;
}
function markerCenterPct(cid) {
  const m = probeMarkers.get(cid);
  const field = $('cell-field');
  if (!m || !field.clientWidth) return null;
  const w = field.clientWidth, h = field.clientHeight, cq = Math.min(w, h) / 100;
  return { x: fieldPct(m.style.left, w, cq), y: fieldPct(m.style.top, h, cq) };
}
// 裂痕：每條放射線拆成好幾段，離中心越遠越細；每段依序畫出（往外延展），收回時反過來。
// 座標用框的實際像素（不拉伸）；u＝框短邊的 1%
var CRACK_SEG_MS = 90;
function crackSegments(mutantId, cx, cy, u) {
  const rnd = cellSeed(`crack:${mutantId}`);
  const n = 7 + Math.floor(rnd() * 4);
  const segs = [];
  let maxSteps = 0;
  for (let i = 0; i < n; i++) {
    let a = (i / n) * Math.PI * 2 + (rnd() - 0.5) * 0.6;
    let x = cx, y = cy;
    const len = (22 + rnd() * 38) * u;
    const steps = 4 + Math.floor(rnd() * 3);
    maxSteps = Math.max(maxSteps, steps);
    for (let k = 0; k < steps; k++) {
      a += (rnd() - 0.5) * 0.9;
      const d = (len / steps) * (0.6 + rnd() * 0.8);
      const nx = x + Math.cos(a) * d, ny = y + Math.sin(a) * d;
      segs.push({ d: `M${x.toFixed(1)} ${y.toFixed(1)} L${nx.toFixed(1)} ${ny.toFixed(1)}`,
        w: 0.45 * u * (1 - k / steps) + 0.12 * u, k, steps });
      x = nx; y = ny;
      // 偶爾岔出一條短的分支（比主幹更細）
      if (k === 1 && rnd() < 0.5) {
        const b = a + (rnd() < 0.5 ? -1 : 1) * (0.5 + rnd() * 0.5);
        const bl = len * (0.2 + rnd() * 0.2);
        segs.push({ d: `M${x.toFixed(1)} ${y.toFixed(1)} L${(x + Math.cos(b) * bl).toFixed(1)} ${(y + Math.sin(b) * bl).toFixed(1)}`,
          w: 0.14 * u, k: k + 1, steps });
      }
    }
  }
  return { segs, maxSteps };
}
// 橘兔（變異回饋的候選）走到被改的條件時，裂痕才開始延展：renderCellBunnies 記下牠預計抵達的時間
var crackArrival = null;
var crackGrowTimer = 0;
function growCracks(svg) {
  svg.classList.remove('is-latent');
  void svg.getBoundingClientRect();
  svg.classList.add('is-growing');
}
function updateMutantCracks(state) {
  const svg = $('cell-cracks');
  const scarsEl = $('cell-scars');
  const seq = state.lastSequence || 0;
  const forward = seq === crackLastSeq + 1;
  crackLastSeq = seq;
  if (!forward) clearTimeout(crackGrowTimer);
  const lb = state.loopB;
  // 要畫的裂痕：處理中的變異；往前一格剛好結束的那個要演收尾
  let drawId = null;
  let exit = null;
  for (const id of lb.order) {
    const m = lb.mutants[id];
    if (m.selectedSeq != null && m.endSeq == null) drawId = id; // 選中後、還沒結束（候選剛被採用時狀態已是「已殺死」，但收尾還沒演）
    if (forward && m.endSeq === seq) { drawId = id; exit = m.outcome; }
  }
  // 沒殺死的留下一個點（收尾那一步要等裂痕收回後才出現）
  const scars = lb.order.map((id) => lb.mutants[id])
    .filter((m) => m.outcome === 'survived' && m.endSeq != null && m.endSeq <= seq && m.condition_id);
  const scarKey = scars.map((m) => `${m.mutant_id}@${m.endSeq === seq && forward ? 'new' : 'old'}`).join('|');
  if (scarsEl.dataset.key !== scarKey) {
    scarsEl.dataset.key = scarKey;
    scarsEl.replaceChildren(...scars.map((m) => {
      const c = markerCenterPct(m.condition_id);
      const dot = document.createElement('i');
      if (c) { dot.style.left = `${c.x}%`; dot.style.top = `${c.y}%`; }
      if (m.endSeq === seq && forward) dot.classList.add('is-new');
      dot.title = `${m.mutant_id} 沒有被殺死`;
      return dot;
    }));
  }
  const m = drawId ? lb.mutants[drawId] : null;
  const c = m?.condition_id ? markerCenterPct(m.condition_id) : null;
  if (!m || !c) { svg.replaceChildren(); svg.dataset.mid = ''; return; }
  const tests = (state.lbTests || []).filter((t) => t.mutantId === drawId && t.ranAt != null);
  // 已經有橘兔抵達過（這一步之前就跑過的候選）：裂痕已經在了
  const arrived = tests.some((t) => t.ranAt < seq || (!forward && t.ranAt <= seq));
  if (svg.dataset.mid !== drawId) {
    svg.dataset.mid = drawId;
    const field = $('cell-field');
    const W = field.clientWidth, H = field.clientHeight;
    svg.setAttribute('viewBox', `0 0 ${W} ${H}`);
    const { segs, maxSteps } = crackSegments(drawId, (c.x / 100) * W, (c.y / 100) * H, Math.min(W, H) / 100);
    svg.innerHTML = segs.map((s) => `<path d="${s.d}" pathLength="1" style="--w:${s.w.toFixed(2)}px;`
      + `--d:${s.k * CRACK_SEG_MS}ms;--rd:${(maxSteps - 1 - s.k) * CRACK_SEG_MS}ms"/>`).join('');
    svg.dataset.steps = String(maxSteps);
    svg.setAttribute('class', arrived ? 'cell-cracks' : 'cell-cracks is-latent');
  }
  const growMs = (Number(svg.dataset.steps) || 6) * CRACK_SEG_MS;
  // 往前播放時，這一步剛有橘兔出發：等牠走到被改的條件才開始延展
  if (forward && svg.classList.contains('is-latent') && tests.some((t) => t.ranAt === seq)) {
    const wait = crackArrival?.mid === drawId ? Math.max(0, crackArrival.at - performance.now()) : 0;
    clearTimeout(crackGrowTimer);
    crackGrowTimer = setTimeout(() => growCracks(svg), wait);
    markVizBusy(wait + growMs);
  }
  if (exit) {
    const latent = svg.classList.contains('is-latent');
    clearTimeout(crackGrowTimer);
    svg.classList.remove('is-growing', 'is-latent');
    void svg.getBoundingClientRect();
    if (latent && exit !== 'killed') { svg.replaceChildren(); svg.dataset.mid = ''; return; } // 沒出現過的直接收掉（疤照留）
    svg.classList.add(`is-${exit}`); // 既有測試就殺死的：裂痕直接整片拓寬
    markVizBusy(exit === 'killed' ? 1100 : exit === 'survived' ? growMs + 200 : 500);
  }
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
  if (!rows.length) { matrix.innerHTML='<div class="matrix-empty">分析完成後顯示條件</div>'; return; }
  const cell = (o) => o ? `<div class="viz-obligation ${escapeHtml(o.status || 'pending')}" title="${escapeHtml(o.status || 'pending')}">${o.status === 'covered' ? '✓' : o.status === 'infeasible' ? '—' : o.status === 'gate_exhausted' ? '✕' : o.status === 'active' ? '●' : o.status === 'pending' ? '○' : '!'}</div>` : '<div class="viz-obligation pending">○</div>';
  matrix.innerHTML = `<div class="viz-matrix-head">Condition</div><div class="viz-matrix-head">${flipLabelHtml('T2F', true)}</div><div class="viz-matrix-head">${flipLabelHtml('F2T', true)}</div>` +
    rows.map(([cid,g]) => `<div class="viz-condition" title="${escapeHtml(g.expression)}">${escapeHtml(cid)} · ${escapeHtml(g.expression)}</div>${cell(g.T2F)}${cell(g.F2T)}`).join('');
}

function renderReplayControls() {
  const total = vizReplay.events.length;
  $('replay-timeline').max = Math.max(0, total - 1);
  $('replay-timeline').value = Math.max(0, vizReplay.cursor);
  $('replay-position').textContent = `事件 ${Math.max(0, vizReplay.cursor + 1)} / ${total}`;
  $('replay-play').textContent = vizReplay.playing ? ' ▌▌' : '▶';
  const modeLabel = vizReplay.mode === 'live' ? '即時執行' : vizReplay.mode === 'evidence' ? '覆蓋形成中...' : vizReplay.mode === 'replay' ? '歷史重播' : '等待執行';
  $('viz-mode-label').textContent = modeLabel;
  $('loopb-mode-label').textContent = modeLabel; // 變異回饋也顯示目前是即時還是歷史重播
  $('viz-live-dot').classList.toggle('live', vizReplay.mode === 'live');
  $('loopb-live-dot').classList.toggle('live', vizReplay.mode === 'live');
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
    // 排程後才開始的動畫（例如走完路才開槍的狙擊）也要等它演完
    const rest = vizAnimBusyUntil - performance.now();
    if (rest > 10) { vizReplay.timer=setTimeout(tick, rest); return; }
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
    vizReplay.timer=setTimeout(tick, vizAnimWait(vizEventHold(vizReplay.events[vizReplay.cursor], 650) / vizReplay.speed));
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

// 動畫循序：每個動畫開始時登記「預計演到幾點」，播放器（重播、即時都一樣）等到那時才推進下一個事件。
// 即時模式下引擎比動畫快時事件會排隊，畫面會落後引擎，但不加速、不跳過
var vizAnimBusyUntil = 0;
function markVizBusy(ms) {
  vizAnimBusyUntil = Math.max(vizAnimBusyUntil, performance.now() + ms);
}
function vizAnimWait(ms) {
  return Math.max(ms, vizAnimBusyUntil - performance.now());
}

function liveVizDelay(event) {
  const delays = {
    run_started:220, instrumentation_started:300, condition_instrumented:320,
    instrumentation_completed:380, obligations_created:420, gap_selected:300,
    candidate_generated:360, test_executed:430, obligation_resolved:320,
    coverage_updated:420, run_completed:350,
  };
  const backlog = vizReplay.events.length - vizReplay.cursor - 1;
  const base = vizEventHold(event, delays[event?.type] || 220);
  return Math.max(backlog > 24 ? 70 : 120, base / vizReplay.speed);
}

// 變異回饋的事件停留時間：點名要快；候選兔子要等牠跳完路線；被狙擊、殺死要留時間演完
function vizEventHold(event, base) {
  const p = event?.payload || {};
  switch (event?.type) {
    case 'mutant_selected': return Math.max(base, 800);
    case 'mutant_resolved': return Math.max(base, 700);
    case 'mutant_skipped': return Math.max(base, p.reason === 'BASELINE_ALREADY_KILLS_GUIDANCE_MUTANT' ? 1000 : 500);
    case 'mutation_candidate_evaluated':
      if (['DUPLICATE', 'INVALID_INPUT', 'UNKNOWN'].includes(p.gap_classification)) return base;
      return Math.max(base, p.accepted_to_suite ? 1000 : 1700);
    case 'test_executed': {
      if (!p.mutant_id) return base;
      const tid = String(p.test_id || '');
      if (!tid.startsWith('C')) return 240;
      const n = Array.isArray(p.conditions) && p.conditions.length ? p.conditions.length
        : testConditionIds({ lines:p.executed_lines || [], conds:null }).length;
      return Math.max(base, bunAnimDuration('in') + 420 + 230 * n); // 先演入場，再沿路線走
    }
    default: return base;
  }
}

function scheduleLiveVizDrain() {
  if (vizReplay.liveTimer || vizReplay.mode !== 'live' || !vizReplay.followLive) return;
  const drain = () => {
    vizReplay.liveTimer = null;
    const rest = vizAnimBusyUntil - performance.now();
    if (rest > 10 && vizReplay.cursor < vizReplay.events.length - 1) { vizReplay.liveTimer = setTimeout(drain, rest); return; }
    if (vizReplay.cursor < vizReplay.events.length - 1) {
      const event = vizReplay.events[vizReplay.cursor + 1];
      vizReplay.state = reduceVizEvent(vizReplay.state, event);
      vizReplay.cursor += 1;
      renderVizState(vizReplay.state);
      vizReplay.liveTimer = setTimeout(drain, vizAnimWait(liveVizDelay(event)));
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

// executed_lines 只有行號：條件寫成多行時只會記到第一行，看不出實際經過哪些條件。
// 結果裡的 probe_records 記錄每個測試案例求值了哪些條件、各是 True 還是 False，補到對應的 test_executed 事件上
function probeRecordsByTest(raw) {
  const condsByTest = new Map();
  (raw?.probe_records || []).forEach((r) => {
    if (!r || !r.test_id || !r.cond_id) return;
    if (!condsByTest.has(r.test_id)) condsByTest.set(r.test_id, []);
    const list = condsByTest.get(r.test_id);
    if (!list.some((c) => c.condition_id === r.cond_id)) list.push({ condition_id:r.cond_id, value:!!r.value, decision:r.decision });
  });
  return condsByTest;
}
function attachProbeRecords(events, raw) {
  const condsByTest = probeRecordsByTest(raw);
  if (!condsByTest.size) return;
  events.forEach((e) => {
    const p = e.payload || {};
    if (e.type === 'test_executed' && !p.conditions && condsByTest.has(p.test_id)) e.payload = { ...p, conditions:condsByTest.get(p.test_id) };
  });
}

function visualizationEventsForResult(raw) {
  const stored=raw.visualization_events || [];
  if (!stored.length) return synthesizeVizEvents(raw);
  const condsByTest = probeRecordsByTest(raw);
  return stored.map((event,index)=>{
    const type = event.event_type || event.type;
    let payload = event.payload || {};
    if (type === 'test_executed' && !payload.conditions && condsByTest.has(payload.test_id)) {
      payload = { ...payload, conditions:condsByTest.get(payload.test_id) };
    }
    return {
      schema_version:1,
      sequence:event.sequence || index+1,
      type,
      layer:event.layer,
      stage:event.stage,
      iteration:payload.iteration ?? event.iteration ?? undefined,
      payload,
    };
  });
}

const vizSidebar = $('test-viz-sidebar');
$('step-progress').prepend(vizSidebar);
$('btn-collapse-viz').remove();
const vizCancel = $('btn-cancel');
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
  dropRequirementPreview();
  $('domain-context').value = draft.text || '';
  parsedRequirements = draft.item_format_version === 3 ? (draft.requirements || []) : [];
  requirementAmbiguities = draft.item_format_version === 3 ? (draft.ambiguities || []) : [];
  renderParsedRequirements();
}

const REQ_CATEGORY_LABELS = { input: '輸入', behavior: '行為', boundary: '邊界' };

// 行為需求的「條件 → 預期結果」，規格判斷就是用這兩樣比對程式輸出
function fmtSpecValue(v) {
  if (v === null || v === undefined) return '—';
  if (typeof v === 'boolean') return v ? 'True' : 'False';
  if (typeof v === 'string') return JSON.stringify(v);
  if (Array.isArray(v)) return v.map(fmtSpecValue).join(' / ');
  return String(v);
}
function requirementRuleHtml(req) {
  if (req.category !== 'behavior') return '';
  if (req.logic_error) {
    return `<div class="req-rule is-error">條件式無法使用：${escapeHtml(req.logic_error)}</div>`;
  }
  const when = req.is_otherwise ? '其他情況' : (req.condition || '');
  if (!when) return '';
  const then = req.expected === null || req.expected === undefined
    ? '<span class="req-rule-missing">未寫明結果</span>'
    : `<code>${escapeHtml(fmtSpecValue(req.expected))}</code>`;
  return `<div class="req-rule"><code>${escapeHtml(when)}</code> → ${then}</div>`;
}

function buildRequirementRows(requirements) {
  return requirements.map((req) => {
    const categoryLabel = REQ_CATEGORY_LABELS[req.category] || req.category;
    const params = (req.parameters || []).map((p) => `<code>${escapeHtml(p)}</code>`).join('');
    return (
      `<tr><td><span class="req-category-badge ${escapeHtml(req.category || '')}">${escapeHtml(categoryLabel)}</span></td>` +
      `<td class="req-statement" title="${escapeHtml('原文：' + (req.source_quote || ''))}">` +
        `<span class="req-statement-id">${escapeHtml(req.id)}</span>${escapeHtml(req.statement)}` +
        requirementRuleHtml(req) + `</td>` +
      `<td class="req-params">${params || '—'}</td></tr>`
    );
  }).join('');
}

function renderParsedRequirements({ fromInput = false } = {}) {
  // 不是使用者打字觸發的（載入、清空、解析完成）：以目前文字當作「已解析」的基準
  if (!fromInput) reqParsedText = parsedRequirements.length ? $('domain-context').value.trim() : null;
  reqError = null;
  renderReqStatus();
  const hasContent = parsedRequirements.length > 0 || requirementAmbiguities.length > 0 ||
    Boolean($('domain-context').value.trim());
  updateNotebookCounts();

  // 解析結果的摘要改由兔兔的對話框說明（見 renderReqStatus）
  $('requirement-summary-hint').classList.add('hidden');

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
function versionLetter(index) {
  let name = '';
  for (let n = index + 1; n > 0; n = Math.floor((n - 1) / 26)) {
    name = String.fromCharCode(65 + (n - 1) % 26) + name;
  }
  return name;
}

function updateNotebookTitle() {
  const code = notebookPage === 'versions';
  $('versions-timeline').hidden = !code;
  $('requirements-version-picker').hidden = code;
  const picker = $(code ? 'versions-timeline' : 'requirements-version-picker');
  const label = picker.selectedOptions[0]?.dataset.versionLabel;
  $('notebook-title').textContent = (code ? '版本歷程' : '需求歷程') + (label ? '．' + label : '');
  updateVersionRevertButton();
}

// 版本歷程「回退到這個版本」：把選取版本的程式碼放回編輯區。會蓋掉編輯區內容，
// 所以第一下只進入確認狀態，3 秒內再按一次才執行
var versionRevertTimer = null;
function updateVersionRevertButton() {
  const btn = $('btn-version-revert');
  const idx = typeof selectedVersionIdx === 'number' ? selectedVersionIdx : null;
  const version = idx != null && typeof currentEnvVersions !== 'undefined' ? currentEnvVersions[idx] : null;
  btn.hidden = notebookPage !== 'versions' || !version;
  btn.disabled = currentStep === 4 || currentStep === 4.5;
  btn.classList.remove('is-confirm');
  clearTimeout(versionRevertTimer);
  const label = version ? versionLetter(idx) : '';
  btn.dataset.label = label;
  btn.title = btn.disabled ? '測試執行中，不能回退' : `回退到版本 ${label}（程式碼放回編輯區）`;
  btn.setAttribute('aria-label', btn.title);
}

async function revertToSelectedVersion() {
  const btn = $('btn-version-revert');
  const idx = selectedVersionIdx;
  const version = currentEnvVersions[idx];
  if (!version || btn.disabled) return;
  if (!btn.classList.contains('is-confirm')) {
    btn.classList.add('is-confirm');
    btn.title = `再按一次：編輯區換成版本 ${btn.dataset.label}（尚未儲存的修改會消失）`;
    btn.setAttribute('aria-label', btn.title);
    clearTimeout(versionRevertTimer);
    versionRevertTimer = setTimeout(updateVersionRevertButton, 3000);
    return;
  }
  btn.disabled = true;
  try {
    const resp = await fetch(appUrl(`/api/environments/${currentEnvId}/versions/${version.id}`));
    const data = await resp.json();
    if (!resp.ok) throw new Error(data.detail || '讀取版本失敗');
    const unchanged = data.source_code === $('source-code').value;
    if (!unchanged) {
      setSourceCode(data.source_code);
      // 已鎖定函式的話跟著換成這個版本的程式碼；函式不存在時 syncLockWithEditor 會清掉選擇並提示
      if (lockedSourceCode) await syncLockWithEditor();
    }
    if (lockedSourceCode || !unchanged) setCodeAnalyzeStatus(unchanged ? `編輯區已經是版本 ${btn.dataset.label}` : `已回退到版本 ${btn.dataset.label}，儲存後會成為新的一版`);
    if (versionCompareMode === 'current') showVersionDiff(idx);
  } catch (err) {
    setCodeAnalyzeStatus(`回退失敗：${err.message}`, 'error');
  } finally {
    updateVersionRevertButton();
  }
}
$('btn-version-revert').onclick = revertToSelectedVersion;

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
  updateNotebookTitle();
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

// 三頁都能按：不在程式碼頁時先切過去再打開（面板在程式碼區）
$('btn-notebook').onclick = () => {
  const onCode = $('test-layout').dataset.focus === 'code';
  if (!onCode) { setTestScreenFocus('code'); if (!notebookOpen) openNotebook(); return; }
  if (notebookOpen) closeNotebook(); else openNotebook();
};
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

// 需求版本：下拉清單只列真正存下來的版本（最新在上），外加最上面的「＋ 新增」。
// ‧ 選最新版本或「新增」：描述欄是可編輯的工作內容，儲存時若內容有變就成為新的一版
// ‧ 選較舊的版本：唯讀預覽，按「還原成這個版本」才套用；選回原本的項目則恢復工作內容
// ‧ 工作內容有未儲存的修改時，切到另一個可編輯項目要先確認，避免默默丟掉
const REQ_NEW = '__new__';
let reqPreview = null;       // { currentText, data }：預覽舊版本時暫存工作內容
let reqWorkingSel = REQ_NEW; // 工作內容對應的項目：REQ_NEW 或最新版本的 id
let reqShownSel = REQ_NEW;   // 下拉選單目前實際顯示的項目（取消切換時要選回去）
let reqLatestId = null;
let reqLatestText = '';
let reqPendingSwitch = null;

function reqIsDirty() {
  const base = reqWorkingSel === REQ_NEW ? '' : reqLatestText;
  return currentRequirementText().trim() !== base.trim();
}

function syncReqPickerLabels() {
  const picker = $('requirements-version-picker');
  const newOpt = picker.querySelector(`option[value="${REQ_NEW}"]`);
  if (newOpt) {
    newOpt.textContent = !reqLatestId ? '尚未儲存'
      : reqWorkingSel === REQ_NEW ? '新內容（未儲存）' : '＋ 新增';
  }
  const latestOpt = reqLatestId && picker.querySelector(`option[value="${reqLatestId}"]`);
  if (latestOpt) {
    const edited = reqWorkingSel === reqLatestId && reqIsDirty();
    latestOpt.textContent = `${latestOpt.dataset.versionLabel} · ${latestOpt.dataset.time}（最新${edited ? '・已修改' : ''}）`;
  }
  updateNotebookTitle();
}

function resetRequirementPicker() {
  dropRequirementPreview();
  reqLatestId = null;
  reqLatestText = '';
  reqWorkingSel = REQ_NEW;
  reqShownSel = REQ_NEW;
  reqPendingSwitch = null;
  const picker = $('requirements-version-picker');
  picker.innerHTML = `<option value="${REQ_NEW}"></option>`;
  picker.disabled = true;
  picker.value = REQ_NEW;
  syncReqPickerLabels();
}

async function refreshRequirementVersionsPicker(envId) {
  const picker = $('requirements-version-picker');
  resetRequirementPicker();
  try {
    const resp = await fetch(appUrl(`/api/environments/${envId}/requirement-versions`));
    const versions = await resp.json();
    if (!resp.ok) throw new Error(versions.detail || '載入需求版本失敗');
    versions.slice().reverse().forEach((v, i) => {
      const opt = document.createElement('option');
      opt.value = v.id;
      opt.dataset.time = fmtTime(v.created_at);
      opt.dataset.versionLabel = versionLetter(versions.length - 1 - i);
      opt.textContent = opt.dataset.versionLabel + ' · ' + opt.dataset.time;
      if (i === 0) reqLatestId = v.id;
      picker.appendChild(opt);
    });
    if (reqLatestId) {
      const latestResp = await fetch(appUrl(`/api/environments/${envId}/requirement-versions/${reqLatestId}`));
      const latest = await latestResp.json();
      reqLatestText = latestResp.ok ? (latest.domain_context || '') : '';
      reqWorkingSel = reqShownSel = reqLatestId;
      picker.disabled = false;
      picker.value = reqLatestId;
    }
  } catch (err) {
    resetRequirementPicker();
  }
  syncReqPickerLabels();
}

// 存檔／送出用的需求文字：預覽舊版本時描述欄顯示的是舊內容，要取預覽前的原文
function currentRequirementText() {
  return reqPreview ? reqPreview.currentText : $('domain-context').value;
}
// 外部要改寫描述欄（開環境、清空、還原草稿）：直接結束預覽，不把舊內容寫回去
function dropRequirementPreview() {
  reqPreview = null;
  exitRequirementPreview();
}

function exitRequirementPreview() {
  const area = $('domain-context');
  if (reqPreview) area.value = reqPreview.currentText;
  reqPreview = null;
  area.readOnly = false;
  $('code-pane-requirements').classList.remove('is-previewing');
  $('btn-req-restore').hidden = true;
  reqShownSel = reqWorkingSel;
  $('requirements-version-picker').value = reqWorkingSel;
  updateNotebookTitle();
}

// 把某個版本的內容（或空白）放進可編輯的工作內容
function loadRequirementWorkingCopy(data) {
  dropRequirementPreview();
  if (!analyzeResult || !lockedSourceCode || !data) {
    $('domain-context').value = data?.domain_context || '';
    parsedRequirements = data?.requirements || [];
    requirementAmbiguities = [];
    renderParsedRequirements();
  } else {
    applyEnvironmentConfigToParamTable({
      domain_context: data.domain_context || '',
      parsed_requirements: data.requirements || [],
      domain_types: data.domain_types || {},
      domain_bounds: data.domain_bounds || {},
    });
  }
  saveRequirementDraft();
}

async function fetchRequirementVersion(rvId) {
  const resp = await fetch(appUrl(`/api/environments/${currentEnvId}/requirement-versions/${rvId}`));
  const data = await resp.json();
  if (!resp.ok) throw new Error(data.detail || '載入失敗');
  return data;
}

async function switchRequirementWorkingCopy(target) {
  reqPendingSwitch = null;
  try {
    const data = target === REQ_NEW ? null : await fetchRequirementVersion(target);
    reqWorkingSel = target;
    loadRequirementWorkingCopy(data);
    if (target === REQ_NEW) {
      $('domain-context').focus();
      setReqStatus('寫下新的需求，儲存後會成為新的一版。', { actions: ['btn-req-template'] });
    }
  } catch (err) {
    $('requirements-version-picker').value = reqShownSel;
    setReqStatus(`載入失敗：${err.message}`, { mood: 'error' });
  }
  syncReqPickerLabels();
}

async function previewRequirementVersion(rvId) {
  $('requirements-used-in').textContent = '載入中…';
  $('requirements-used-in').classList.remove('hidden');
  try {
    const data = await fetchRequirementVersion(rvId);
    if ($('requirements-version-picker').value !== rvId) return; // 載入期間又換了選項
    const area = $('domain-context');
    if (!reqPreview) reqPreview = { currentText: area.value };
    reqPreview.data = data;
    reqShownSel = rvId;
    updateNotebookTitle();
    area.value = data.domain_context || '';
    area.readOnly = true;
    $('code-pane-requirements').classList.add('is-previewing');
    $('btn-req-restore').hidden = false;
    setReqStatus('正在檢視舊版本（唯讀）。');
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

$('requirements-version-picker').addEventListener('change', async () => {
  const picker = $('requirements-version-picker');
  const target = picker.value;
  reqPendingSwitch = null;
  if (target === reqWorkingSel) {
    exitRequirementPreview();
    renderParsedRequirements({ fromInput: true });
    return;
  }
  if (target !== REQ_NEW && target !== reqLatestId) {
    await previewRequirementVersion(target);
    return;
  }
  // 換到另一個可編輯項目（新增 ↔ 最新）：有未儲存的修改要先確認
  if (reqIsDirty()) {
    picker.value = reqShownSel;
    reqPendingSwitch = target;
    setReqStatus('切換會捨棄還沒儲存的需求修改。', { actions: ['btn-req-discard'], mood: 'error' });
    return;
  }
  await switchRequirementWorkingCopy(target);
});

$('btn-req-discard').addEventListener('click', () => {
  if (!reqPendingSwitch) return;
  const target = reqPendingSwitch;
  $('requirements-version-picker').value = target;
  switchRequirementWorkingCopy(target);
});

$('btn-req-restore').addEventListener('click', () => {
  if (!reqPreview?.data) return;
  const data = reqPreview.data;
  // 還原 = 以舊版本的內容當作新的工作內容，儲存後成為新的一版
  reqWorkingSel = REQ_NEW;
  loadRequirementWorkingCopy(data);
  syncReqPickerLabels();
  setReqStatus('已還原成選取的版本，輸入範圍也一併換回；儲存後會成為新的一版。', { mood: 'done' });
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
  renderTargetList();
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

// 重新鎖定同一個函式（例如掀開改過程式碼再蓋回去）時，保留使用者填好的輸入範圍與需求；
// 換成別的函式才重新開始
// 每個函式各自填好的輸入範圍（以函式名稱為鍵）；換環境、開新程式時清空
var paramStateByFunction = {};
function captureConfigState() {
  // 另外記下每列欄位的原始內容：只填了最小值或最大值的列，collectParamState 不會收進去
  const cells = {};
  document.querySelectorAll('#param-table tbody tr').forEach((row) => {
    const name = row.querySelector('.param-type')?.dataset.param;
    if (!name) return;
    cells[name] = {
      min: row.querySelector('.param-min')?.value,
      max: row.querySelector('.param-max')?.value,
      restrict: row.querySelector('.param-bool-restrict')?.value,
    };
  });
  return {
    params: collectParamState(),
    cells,
    reqText: currentRequirementText(),
    requirements: parsedRequirements,
    ambiguities: requirementAmbiguities,
  };
}
function restoreConfigState(saved) {
  const fn = analyzeResult.functions[selectedFuncIdx];
  const freeVars = new Set(fn.free_vars || []);
  const types = {};
  Object.entries(fn.param_types).forEach(([name, typ]) => { types[name] = saved.params.domain_types[name] || typ; });
  Object.entries(saved.params.domain_types).forEach(([name, typ]) => { if (freeVars.has(name)) types[name] = typ; });
  const bounds = {};
  Object.keys(types).forEach((name) => { if (saved.params.domain_bounds[name]) bounds[name] = saved.params.domain_bounds[name]; });
  applyEnvironmentConfigToParamTable({
    domain_context: saved.reqText,
    parsed_requirements: saved.requirements,
    domain_types: types,
    domain_bounds: bounds,
  });
  requirementAmbiguities = saved.ambiguities;
  renderParsedRequirements();
  document.querySelectorAll('#param-table tbody tr').forEach((row) => {
    const name = row.querySelector('.param-type')?.dataset.param;
    const cell = name && saved.cells[name];
    if (!cell) return;
    const min = row.querySelector('.param-min');
    const max = row.querySelector('.param-max');
    const restrict = row.querySelector('.param-bool-restrict');
    if (min && cell.min !== undefined) min.value = cell.min;
    if (max && cell.max !== undefined) max.value = cell.max;
    if (restrict && cell.restrict !== undefined) restrict.value = cell.restrict;
  });
}

async function lockFunctionFromSlot(funcName) {
  if (currentStep === 4 || currentStep === 4.5) return false; // 生成進行中不換對象
  const current = $('source-code').value;
  const fresh = draftAnalysis && draftAnalysis.source === current ? draftAnalysis : await runDraftAnalyze();
  if (!fresh) return false;
  const idx = fresh.data.functions.findIndex((f) => f.name === funcName);
  if (idx < 0) return false;
  const prevName = lockedSourceCode && analyzeResult ? analyzeResult.functions[selectedFuncIdx]?.name : null;
  const keep = prevName === funcName ? captureConfigState() : null;
  // 換到別的函式前，先記下目前這個函式填好的輸入範圍，換回來時還原
  if (prevName && prevName !== funcName && paramStateByFunction) paramStateByFunction[prevName] = captureConfigState();
  analyzeResult = fresh.data;
  selectedFuncIdx = idx;
  lockCurrentSourceCode(current.trim());
  renderStep1FuncPicker();
  renderConfigStep();
  if (keep) restoreConfigState(keep);
  else if (paramStateByFunction?.[funcName]) {
    // 只還原這個函式的範圍；需求描述是整個環境共用的，維持目前的內容
    restoreConfigState({ ...paramStateByFunction[funcName],
      reqText: currentRequirementText(), requirements: parsedRequirements, ambiguities: requirementAmbiguities });
  }
  highlightLockedFunction(funcName);
  // 蓋上後進入「實驗設定」：右側箭頭即可前往，但不自動移動鏡頭，讓蓋玻片落下的動畫看得到
  currentStep = 2;
  renderStepper();
  return true;
}

// 掀開後改過程式碼：鎖定內容要換成編輯區的最新版本，不能沿用掀開前的舊快照
// （生成時存檔用的是編輯區的程式碼，鎖定畫面／參數若還是舊的，兩邊會對不上）。
// 回傳 false 表示原本選的函式在新程式碼裡找不到了，選擇已被清除。
async function syncLockWithEditor() {
  if (!lockedSourceCode || !analyzeResult) return true;
  if ($('source-code').value.trim() === lockedSourceCode) return true;
  const name = analyzeResult.functions[selectedFuncIdx]?.name;
  if (await lockFunctionFromSlot(name)) return true;
  clearFunctionSelection();
  setCodeAnalyzeStatus(`程式碼裡找不到函式 ${name}，請在行號旁重新選擇`, 'error');
  return false;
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
function clearFunctionSelection() {
  lockedSourceCode = null;
  lockedHighlightRange = null;
  $('func-highlight-locked').innerHTML = '';
  $('func-slots-locked').innerHTML = ''; $('func-gutter-locked').innerHTML = '';
  goToStep(1); // 回到製片：可編輯的原始碼，蓋玻片按鈕隱藏
}
function removeFunctionSelection() {
  if (currentStep === 4 || currentStep === 4.5) return; // 生成進行中不可移除
  const done = clearFunctionSelection;
  const reduce = matchMedia('(prefers-reduced-motion: reduce)').matches;
  if (reduce || !playCoverSlip('is-lifting')) done();
  else setTimeout(done, 320);
}
$('btn-cover-toggle').onclick = async () => {
  if (codeTab === 'locked') { liftCoverSlip(); return; }
  const unchanged = $('source-code').value.trim() === lockedSourceCode;
  if (!(await syncLockWithEditor())) return;
  if (unchanged) switchCodeTab('locked'); // 有改過的話 lockFunctionFromSlot 已經蓋上了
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
// 每家供應商各自記住上次選的模型：換回來時沿用，不會被別家的模型名稱蓋掉
var llmLastModelByProvider = {};
var llmAutoPickModel = false; // 換供應商後，等模型清單回來再自動挑一個這把金鑰能用的
function commitActiveLlm() {
  if ($('active-llm-fields').classList.contains('hidden')) return;
  activeLlm = {
    provider: $('active-llm-provider').value,
    model: $('active-llm-model').value.trim(),
  };
  if (activeLlm.model && llmLastModelByProvider) llmLastModelByProvider[activeLlm.provider] = activeLlm.model;
  saveActiveLlm();
  refreshLlmDisplays();
}
$('active-llm-provider').onchange = () => {
  const provider = $('active-llm-provider').value;
  $('active-llm-model').value = llmLastModelByProvider[provider] || LLM_DEFAULT_MODELS[provider] || '';
  llmAutoPickModel = true;
  commitActiveLlm();
  renderModelOptions();
  refreshModelOptions();
};
$('active-llm-model').addEventListener('input', () => {
  llmAutoPickModel = false; // 使用者自己打的，不要替他換掉
  commitActiveLlm();
  renderModelOptions();
});

// ── 模型清單：向 AI 廠商查這把金鑰實際能用的模型，讓使用者用選的、不用記完整 ID ──
// 走「測試連線」同一支 API（它本來就會呼叫各家的 /models）；查不到時保留自行輸入。
const LLM_CUSTOM_MODEL = '__custom__';
const llmModelCache = {}; // provider → string[]（只記成功查到的）
const llmModelPending = {};

async function loadProviderModels(provider, { force = false } = {}) {
  if (!force && llmModelCache[provider]) return llmModelCache[provider];
  if (llmModelPending[provider]) return llmModelPending[provider];
  const creds = providerCreds[provider] || {};
  if (provider !== 'ollama' && !creds.api_key) return null;
  llmModelPending[provider] = (async () => {
    try {
      const resp = await fetch(appUrl('/api/test-llm-connection'), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          provider,
          api_key: creds.api_key || '',
          base_url: providerCreds.ollama?.base_url || 'http://localhost:11434',
        }),
      });
      const data = await resp.json();
      if (resp.ok && data.ok && Array.isArray(data.models) && data.models.length) {
        llmModelCache[provider] = data.models;
      }
    } catch (err) {
      // 查不到清單不影響使用：模型欄位維持自行輸入
    } finally {
      delete llmModelPending[provider];
    }
    return llmModelCache[provider] || null;
  })();
  return llmModelPending[provider];
}

function renderModelOptions() {
  const provider = $('active-llm-provider').value;
  const models = llmModelCache[provider];
  const sel = $('active-llm-model-select');
  const input = $('active-llm-model');
  const model = input.value.trim();
  const warn = $('llm-model-warning');
  const warnIcon = $('llm-model-warn-icon');
  if (!models) {
    sel.hidden = true;
    input.hidden = false;
    warn.classList.add('hidden');
    warnIcon.hidden = true;
    return;
  }
  let known = models.includes(model);
  // 剛換供應商、而預設／上次的模型不在這把金鑰的清單裡：自動改用清單裡的（優先預設模型，否則第一個）
  if (!known && llmAutoPickModel && models.length) {
    const preferred = models.includes(LLM_DEFAULT_MODELS[provider]) ? LLM_DEFAULT_MODELS[provider] : models[0];
    input.value = preferred;
    known = true;
    commitActiveLlm();
  }
  if (models.length) llmAutoPickModel = false;
  const pick = input.value.trim();
  sel.innerHTML = models.map((m) => `<option value="${escapeHtml(m)}">${escapeHtml(m)}</option>`).join('') +
    `<option value="${LLM_CUSTOM_MODEL}">其他（自行輸入）</option>`;
  sel.hidden = false;
  if (known) {
    sel.value = pick;
    input.hidden = true;
  } else {
    sel.value = LLM_CUSTOM_MODEL;
    input.hidden = false;
  }
  // 查不到模型：模型右邊的警告符號，說明放在滑鼠提示（不再佔訊息列）
  warn.classList.add('hidden');
  warnIcon.hidden = known || !pick;
  warnIcon.title = `這把金鑰查不到模型「${pick}」，請從清單選一個可用的模型`;
  warnIcon.setAttribute('aria-label', warnIcon.title);
}

async function refreshModelOptions({ force = false } = {}) {
  const provider = $('active-llm-provider').value;
  if (!provider || $('active-llm-fields').classList.contains('hidden')) return;
  await loadProviderModels(provider, { force });
  if ($('active-llm-provider').value === provider) renderModelOptions();
}

// AI 供應商／模型選單改成「滾輪」：平常褐色的「› 文字 ‹」，點一下變主題紅並進入可滾動狀態，
// 滾輪或方向鍵逐一切換選項；再點一下、點旁邊、Esc／Enter 結束。底下仍是原本的 <select>，
// 切換時照常觸發 change，其他程式不用改
function makeSelectWheel(sel, { label } = {}) {
  const btn = document.createElement('button');
  btn.type = 'button';
  btn.className = 'ctl-wheel';
  btn.setAttribute('aria-label', sel.getAttribute('aria-label') || '選擇');
  btn.innerHTML = '<span class="ctl-wheel-peek is-prev" aria-hidden="true"></span>'
    + '<span class="ctl-wheel-arrow is-prev" title="上一個"><svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m15 18-6-6 6-6"/></svg></span>'
    + '<span class="ctl-wheel-text"></span>'
    + '<span class="ctl-wheel-arrow is-next" title="下一個"><svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m9 18 6-6-6-6"/></svg></span>'
    + '<span class="ctl-wheel-peek is-next" aria-hidden="true"></span>';
  sel.classList.add('wheel-native');
  sel.after(btn);
  // 前一格／後一格（循環、略過停用的選項）：作用中時顯示在上下兩側
  const neighbor = (dir) => {
    const opts = [...sel.options];
    if (opts.length < 2) return '';
    let i = sel.selectedIndex;
    for (let n = 0; n < opts.length; n++) {
      i = (i + dir + opts.length) % opts.length;
      if (!opts[i].disabled) break;
    }
    return i === sel.selectedIndex ? '' : opts[i].textContent;
  };
  const sync = () => {
    btn.querySelector('.ctl-wheel-text').textContent = (label && label()) || sel.selectedOptions[0]?.textContent || '';
    btn.querySelector('.ctl-wheel-peek.is-prev').textContent = neighbor(-1);
    btn.querySelector('.ctl-wheel-peek.is-next').textContent = neighbor(1);
    btn.hidden = sel.hidden;
    btn.disabled = sel.disabled;
    btn.title = btn.querySelector('.ctl-wheel-text').textContent;
  };
  btn._sync = sync;
  // 程式直接設定 value／selectedIndex 不會觸發事件，攔截這兩個屬性來同步顯示
  const proto = HTMLSelectElement.prototype;
  ['value', 'selectedIndex'].forEach((prop) => {
    const d = Object.getOwnPropertyDescriptor(proto, prop);
    Object.defineProperty(sel, prop, { configurable: true, get() { return d.get.call(this); }, set(v) { d.set.call(this, v); sync(); } });
  });
  new MutationObserver(sync).observe(sel, { childList: true, subtree: true, attributes: true, characterData: true });
  sel.addEventListener('change', sync);
  const setActive = (on) => { btn.classList.toggle('is-active', on); btn.setAttribute('aria-pressed', String(on)); };
  const step = (dir) => {
    const opts = [...sel.options];
    let i = sel.selectedIndex;
    for (let n = 0; n < opts.length; n++) {
      i = (i + dir + opts.length) % opts.length;
      if (!opts[i].disabled) break;
    }
    if (i === sel.selectedIndex) return;
    sel.selectedIndex = i;
    // 左右轉盤：文字朝滾動方向滑入
    btn.classList.remove('slide-next', 'slide-prev');
    void btn.offsetWidth;
    btn.classList.add(dir > 0 ? 'slide-next' : 'slide-prev');
    sel.dispatchEvent(new Event('change', { bubbles: true }));
  };
  let lastWheel = 0;
  btn.addEventListener('click', (e) => {
    // 兩側箭頭＝選擇器：直接切到上／下一個（不切換作用狀態）；點中間才開關滾輪
    const arrow = e.target.closest('.ctl-wheel-arrow');
    if (arrow) { step(arrow.classList.contains('is-prev') ? -1 : 1); return; }
    setActive(!btn.classList.contains('is-active'));
  });
  btn.addEventListener('blur', () => setActive(false));
  btn.addEventListener('wheel', (e) => {
    if (!btn.classList.contains('is-active')) return;
    e.preventDefault();
    const now = performance.now();
    if (now - lastWheel < 110) return; // 一格一格切，不要一滑就跳很多個
    lastWheel = now;
    const d = Math.abs(e.deltaX) > Math.abs(e.deltaY) ? e.deltaX : e.deltaY; // 觸控板左右滑也算
    step(d > 0 ? 1 : -1);
  }, { passive: false });
  btn.addEventListener('keydown', (e) => {
    if (!btn.classList.contains('is-active')) return;
    if (['ArrowDown', 'ArrowRight'].includes(e.key)) { e.preventDefault(); step(1); }
    else if (['ArrowUp', 'ArrowLeft'].includes(e.key)) { e.preventDefault(); step(-1); }
    else if (['Escape', 'Enter'].includes(e.key)) { e.preventDefault(); setActive(false); }
  });
  sync();
  return btn;
}
makeSelectWheel($('active-llm-provider'));
// 模型滾輪停在「其他（自行輸入）」時，顯示使用者打的模型名稱
const modelWheel = makeSelectWheel($('active-llm-model-select'), {
  label: () => ($('active-llm-model-select').value === LLM_CUSTOM_MODEL && $('active-llm-model').value.trim()) || '',
});

// 查不到模型的警告符號放進模型滾輪裡、右邊「‹」的左側
modelWheel.insertBefore($('llm-model-warn-icon'), modelWheel.querySelectorAll('.ctl-wheel-arrow')[1]);

// 選到「其他」：滾輪原地變成輸入框；打完（Enter／Esc／點旁邊）變回滾輪
function startModelTyping() {
  const input = $('active-llm-model');
  document.querySelector('.ctl-run').classList.add('is-model-typing');
  input.hidden = false;
  input.focus();
  input.select();
}
function endModelTyping() {
  const run = document.querySelector('.ctl-run');
  if (!run.classList.contains('is-model-typing')) return;
  run.classList.remove('is-model-typing');
  commitActiveLlm();
  renderModelOptions(); // 打的剛好是清單裡的模型：滾輪直接停在那一格
  modelWheel._sync();
}
$('active-llm-model').addEventListener('blur', endModelTyping);
$('active-llm-model').addEventListener('keydown', (e) => {
  if (e.key === 'Enter' || e.key === 'Escape') { e.preventDefault(); e.currentTarget.blur(); }
});
$('active-llm-model').addEventListener('input', () => modelWheel._sync());

$('active-llm-model-select').addEventListener('change', () => {
  const value = $('active-llm-model-select').value;
  if (value === LLM_CUSTOM_MODEL) {
    startModelTyping();
    return;
  }
  $('active-llm-model').value = value;
  commitActiveLlm();
  renderModelOptions();
});
['settings-openai-key', 'settings-anthropic-key', 'settings-groq-key', 'settings-ollama-url'].forEach((id) => {
  $(id).addEventListener('input', populateActiveLlmPicker);
  $(id).addEventListener('change', () => {
    Object.keys(llmModelCache).forEach((p) => delete llmModelCache[p]);
    refreshModelOptions({ force: true });
  });
});
setTimeout(() => refreshModelOptions(), 0);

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
    if (data.ok && Array.isArray(data.models) && data.models.length) {
      llmModelCache[provider] = data.models;
      if ($('active-llm-provider').value === provider) renderModelOptions();
    }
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
  // 步驟 1（選函式）已移到左側程式碼；控制台在步驟 1、2 都顯示，步驟 1 時是「尚未選擇」的狀態
  const panelStep = currentStep === 1 ? 2 : currentStep;
  document.querySelectorAll('.step-dot').forEach((el) => {
    el.classList.toggle('active', Number(el.dataset.step) === panelStep);
  });
  // 生成中（4／4.5）控制台不換頁：測試對象框維持原尺寸、細胞拉近到滿版，生成資訊以半透明面板浮在上方；
  // 結束（5）時拉遠回細胞群，結果看右邊的報告
  const generating = panelStep === 4 || panelStep === 4.5;
  const config = $('step-config');
  if (generating && !config.classList.contains('is-generating')) {
    config.style.setProperty('--gen-target-h', `${$('ctl-target').offsetHeight}px`);
  }
  document.querySelectorAll('.step-panel-body').forEach((el) => {
    const step = Number(el.dataset.step);
    el.classList.toggle('active', el === config ? [2, 4, 4.5, 5].includes(panelStep) : step === panelStep && step !== 5);
  });
  config.classList.toggle('is-generating', generating);
  $('stepper').classList.toggle('is-generating', generating);
  placeGenerationPanel();
  const hasTarget = !!lockedSourceCode && !!analyzeResult;
  config.classList.toggle('is-empty', !hasTarget);
  document.querySelectorAll('#step-config .ctl-gated').forEach((el) => { el.inert = !hasTarget || generating; });
  renderTargetList();
  setCellFocus(generating);
  if (typeof updateCellHint === 'function') updateCellHint();
  renderReqStatus();
  $('shared-replay-controls').classList.toggle('hidden', currentStep !== 4 && currentStep !== 4.5);
  // 生成進行中：隱藏「選擇」虛線框與「移除選擇」，避免中途換掉測試對象
  $('code-pane-locked').classList.toggle('is-running', currentStep === 4 || currentStep === 4.5);
}


// 生成資訊（即時缺口矩陣）放在中間右邊那張卡片的位置（生成時取代「輸入範圍」）：
// 量出卡片相對 #stepper 的位置與大小（換成百分比），生成面板蓋在同一塊上；版面縮放時跟著更新
function placeGenerationPanel() {
  const stepper = $('stepper');
  if (!stepper.classList.contains('is-generating')) return;
  const box = document.querySelector('#step-config .ctl-params').getBoundingClientRect();
  const frame = stepper.getBoundingClientRect();
  if (!box.width || !frame.width) return;
  const pct = (v, total) => `${((v / total) * 100).toFixed(3)}%`;
  stepper.style.setProperty('--gen-l', pct(box.left - frame.left, frame.width));
  stepper.style.setProperty('--gen-t', pct(box.top - frame.top, frame.height));
  stepper.style.setProperty('--gen-w', pct(box.width, frame.width));
  stepper.style.setProperty('--gen-h', pct(box.height, frame.height));
}
new ResizeObserver(placeGenerationPanel).observe($('stepper'));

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

// 測試對象：程式碼裡每個函式是一顆漂浮的細胞。大小＝判斷條件數（沒有條件的是淡色空殼），
// 被選中的是紅色；點一下＝選取（左邊鎖定範圍跟著換）。游標停在細胞上時鏡頭以它為中心拉近，
// 顯示完整簽名、條件數和眼睛（跳到程式碼區並捲到 def 那一行）。背景跟著游標微微錯位。
var EYE_SVG = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M2 12s3.6-7 10-7 10 7 10 7-3.6 7-10 7S2 12 2 12z"/><circle cx="12" cy="12" r="3"/></svg>';
var cellField = { cells: new Map(), zoomed: null, hoverTimer: null, w: 0, h: 0, raf: 0, pointer: null, sx: 0, sy: 0 };
var CELL_COLORS = ['#efc9c4', '#f2d6bb', '#ece0b4', '#d3e3bf', '#bfdfd2', '#bcd9e3', '#c6cfea', '#d8cbe6', '#ebc8db'];
var cellReduceMotion = window.matchMedia ? window.matchMedia('(prefers-reduced-motion: reduce)') : null;

function cellSeed(name) {
  let h = 2166136261;
  for (const ch of name) { h ^= ch.codePointAt(0); h = Math.imul(h, 16777619); }
  let t = h >>> 0;
  return () => {
    t = (t + 0x6D2B79F5) | 0;
    let r = Math.imul(t ^ (t >>> 15), t | 1);
    r ^= r + Math.imul(r ^ (r >>> 7), r | 61);
    return ((r ^ (r >>> 14)) >>> 0) / 4294967296;
  };
}

function selectedFunctionName() {
  return lockedSourceCode && analyzeResult ? analyzeResult.functions[selectedFuncIdx]?.name : null;
}

function createCell(name) {
  const stage = $('step2-target-label');
  let lines = stage.querySelector('svg.cell-lines');
  if (!lines) {
    lines = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    lines.setAttribute('class', 'cell-lines');
    lines.setAttribute('aria-hidden', 'true');
    stage.prepend(lines);
  }
  const rnd = cellSeed(name);
  const el = document.createElement('button');
  el.type = 'button';
  el.className = 'cell';
  el.setAttribute('role', 'option');
  // 每個函式固定一個顏色：明度高、飽和度略低的柔和色（依名稱決定，重新分析不會變色）
  el.style.setProperty('--cell-color', CELL_COLORS[Math.floor(rnd() * CELL_COLORS.length)]);
  const line = document.createElementNS('http://www.w3.org/2000/svg', 'line');
  line.setAttribute('class', 'cell-line');
  lines.appendChild(line);
  const tag = document.createElement('span');
  tag.className = 'cell-tag';
  stage.append(el, tag);
  const c = { name, el, tag, line, fn: null, x: null, y: null, r: 0, dx: 0, dy: 0, ox: 0, oy: 0, depth: 0.6, rnd,
    phase: rnd() * Math.PI * 2, speed: 0.35 + rnd() * 0.35 };
  el.onclick = () => {
    if (currentStep === 4 || currentStep === 4.5 || c.name === selectedFunctionName()) return;
    lockFunctionFromSlot(c.name);
  };
  el.onfocus = () => zoomToCell(c);
  el.onblur = (e) => { if (!$('cell-info').contains(e.relatedTarget)) scheduleCellZoomOut(); };
  return c;
}

function renderTargetList() {
  if (!cellField) return; // 載入初期 renderStepper 會先呼叫一次，此時細胞模組還沒初始化
  const stage = $('step2-target-label');
  const fns = draftAnalysis?.data.functions || analyzeResult?.functions || [];
  const selected = selectedFunctionName();
  stage.classList.toggle('is-running', currentStep === 4 || currentStep === 4.5);
  $('ctl-target-empty').hidden = fns.length > 0;
  const names = new Set(fns.map((f) => f.name));
  for (const [name, c] of cellField.cells) {
    if (names.has(name)) continue;
    if (cellField.zoomed === c) cellZoomOut();
    c.el.remove(); c.tag.remove(); c.line.remove();
    cellField.cells.delete(name);
  }
  fns.forEach((f) => {
    let c = cellField.cells.get(f.name);
    if (!c) { c = createCell(f.name); cellField.cells.set(f.name, c); }
    c.fn = f;
    const conds = f.condition_count || 0;
    const isSel = f.name === selected;
    c.el.classList.toggle('is-shell', conds === 0);
    c.el.classList.toggle('is-selected', isSel);
    c.el.setAttribute('aria-selected', String(isSel));
    c.el.setAttribute('aria-label', `${f.signature || f.name}，${conds ? `${conds} 個條件` : '沒有判斷條件'}`);
    c.tag.textContent = f.name;
    c.tag.classList.toggle('is-selected', isSel);
  });
  layoutCells();
  if (cellField.zoomed) showCellInfo(cellField.zoomed);
  if (!cellField.raf) cellField.raf = requestAnimationFrame(cellTick);
}

// 大小：面積跟（1＋條件數）成正比，總面積約佔視野的 15%，再夾在上下限之間；
// 位置：依函式名稱固定的亂數起點，再把重疊的推開——重新分析時細胞不會亂跳
function layoutCells() {
  const field = $('cell-field');
  const w = field.clientWidth;
  const h = field.clientHeight;
  if (!w || !h) return;
  const list = [...cellField.cells.values()];
  if (cellField.w && (cellField.w !== w || cellField.h !== h)) {
    list.forEach((c) => { if (c.x !== null) { c.x *= w / cellField.w; c.y *= h / cellField.h; } });
  }
  cellField.w = w; cellField.h = h;
  if (!list.length) return;
  const weights = list.map((c) => Math.sqrt(1 + (c.fn?.condition_count || 0)));
  const scale = Math.sqrt((0.15 * w * h) / (Math.PI * weights.reduce((a, b) => a + b * b, 0)));
  const short = Math.min(w, h);
  const rMax = short * 0.14;
  const rMin = short * 0.032;
  // 所有距離都以視野短邊的 1% 為單位（u），框變大變小時位移、間距、標籤位置一起縮放
  const u = short / 100;
  cellField.u = u;
  list.forEach((c, i) => { c.r = Math.max(rMin, Math.min(rMax, scale * weights[i])); });
  // 景深：越大的細胞看起來越近，跟游標的視差位移也越大
  const rs = list.map((c) => c.r);
  const lo = Math.min(...rs);
  const span = Math.max(...rs) - lo || 1;
  list.forEach((c) => { c.depth = 0.45 + 0.55 * ((c.r - lo) / span); });
  const pad = 3 * u;
  const clamp = (c) => {
    c.x = Math.max(pad + c.r, Math.min(w - pad - c.r, c.x));
    c.y = Math.max(pad + c.r + 3.5 * u, Math.min(h - pad - c.r, c.y));
  };
  list.forEach((c) => {
    if (c.x === null) { c.x = c.rnd() * w; c.y = c.rnd() * h; }
    clamp(c);
  });
  for (let it = 0; it < 120; it++) {
    let moved = false;
    for (let i = 0; i < list.length; i++) {
      for (let j = i + 1; j < list.length; j++) {
        const a = list[i];
        const b = list[j];
        let dx = b.x - a.x;
        let dy = b.y - a.y;
        let d = Math.hypot(dx, dy);
        const min = a.r + b.r + 5.5 * u;
        if (d >= min) continue;
        if (d < 0.01) { dx = 1; dy = 0; d = 1; }
        const push = (min - d) / 2;
        a.x -= (dx / d) * push; a.y -= (dy / d) * push;
        b.x += (dx / d) * push; b.y += (dy / d) * push;
        clamp(a); clamp(b);
        moved = true;
      }
    }
    if (!moved) break;
  }
  list.forEach((c) => {
    c.el.style.width = `${2 * c.r}px`;
    c.el.style.height = `${2 * c.r}px`;
  });
  // 標籤方向：四個斜角裡挑離其他細胞、其他標籤、視野邊緣最遠的那個（大細胞先挑）
  const placed = [];
  [...list].sort((a, b) => b.r - a.r).forEach((c) => {
    const tw = c.tag.offsetWidth || 60;
    c.tw = tw;
    let best = null;
    for (const side of [1, -1]) {
      for (const up of [-1, 1]) {
        const cx = c.x + side * (c.r * 0.72 + 4.4 * u + tw / 2);
        const cy = c.y + up * (c.r * 0.72 + 2.6 * u);
        let score = Math.min(cx - tw / 2, w - cx - tw / 2, cy - 2.4 * u, h - cy - 2.4 * u) * 2;
        list.forEach((o) => { if (o !== c) score = Math.min(score, Math.hypot(o.x - cx, o.y - cy) - o.r - tw / 3); });
        placed.forEach((p) => { score = Math.min(score, Math.max(Math.abs(p.x - cx) - (p.w + tw) / 2, Math.abs(p.y - cy) - 4 * u)); });
        if (!best || score > best.score) best = { score, side, up, cx, cy };
      }
    }
    c.side = best.side;
    c.up = best.up;
    placed.push({ x: best.cx, y: best.cy, w: tw });
  });
  // 標籤推開：選好方向後，標籤之間、標籤壓到別的細胞時，沿上下方向互相推開（最多 80 輪），
  // 推的距離存在 c.labelDy，漂浮時標籤跟著細胞走、相對位置不變；引線會拉到推開後的位置
  const labelBox = (c) => {
    const tw = c.tw || 60;
    const th = c.th || 3.6 * u;
    const ex = c.x + c.side * c.r * 0.72;
    const lx = ex + c.side * 3.5 * u;
    const left = c.side > 0 ? lx + 0.9 * u : lx - 0.9 * u - tw;
    const cy = c.y + c.up * (c.r * 0.72 + 2.6 * u) + c.labelDy;
    return { left, right: left + tw, cy, th };
  };
  list.forEach((c) => { c.labelDy = 0; c.th = c.tag.offsetHeight || 3.6 * u; });
  const gapY = 0.8 * u;
  for (let it = 0; it < 80; it++) {
    let moved = false;
    for (let i = 0; i < list.length; i++) {
      const a = list[i];
      const A = labelBox(a);
      for (let j = i + 1; j < list.length; j++) {
        const b = list[j];
        const B = labelBox(b);
        if (A.right <= B.left || B.right <= A.left) continue; // 左右沒有重疊
        const need = (A.th + B.th) / 2 + gapY;
        const dy = B.cy - A.cy;
        if (Math.abs(dy) >= need) continue;
        const push = (need - Math.abs(dy)) / 2;
        const dir = dy >= 0 ? 1 : -1;
        a.labelDy -= dir * push;
        b.labelDy += dir * push;
        moved = true;
      }
      // 標籤壓到別的細胞：往遠離那顆細胞的方向推
      list.forEach((o) => {
        if (o === a) return;
        const L = labelBox(a);
        const nx = Math.max(L.left, Math.min(o.x, L.right));
        const ny = Math.max(L.cy - L.th / 2, Math.min(o.y, L.cy + L.th / 2));
        const d = Math.hypot(o.x - nx, o.y - ny);
        if (d >= o.r + 0.6 * u) return;
        const dir = L.cy >= o.y ? 1 : -1;
        a.labelDy += dir * Math.min(o.r + 0.6 * u - d + 0.5, 3 * u);
        moved = true;
      });
    }
    // 留在框內
    list.forEach((c) => {
      const L = labelBox(c);
      if (L.cy - L.th / 2 < 1.2 * u) c.labelDy += 1.2 * u - (L.cy - L.th / 2);
      if (L.cy + L.th / 2 > h - 1.2 * u) c.labelDy -= (L.cy + L.th / 2) - (h - 1.2 * u);
    });
    if (!moved) break;
  }
}

function cellTick(t) {
  cellField.raf = requestAnimationFrame(cellTick);
  const field = $('cell-field');
  if (document.hidden || !field.offsetParent) return;
  if (field.clientWidth !== cellField.w || field.clientHeight !== cellField.h) layoutCells();
  const still = cellReduceMotion?.matches;
  const s = t / 1000;
  const u = cellField.u || 3;
  // 游標位置（-0.5～0.5）平滑跟隨；離開視野時回到 0
  const p = cellField.pointer;
  cellField.sx += ((p ? p.nx : 0) - cellField.sx) * 0.08;
  cellField.sy += ((p ? p.ny : 0) - cellField.sy) * 0.08;
  for (const c of cellField.cells.values()) {
    if (c.x === null) continue;
    if (!still && c !== cellField.zoomed && c !== cellField.focused) {
      c.dx = Math.sin(s * c.speed + c.phase) * 1.4 * u;
      c.dy = Math.cos(s * c.speed * 0.8 + c.phase * 1.3) * 1.1 * u;
      // 游標進來時的位移：整群跟著游標方向輕微視差（大細胞移得多），
      // 游標附近的細胞再往游標靠幾 px。總量只有幾 px，不會讓人點不到
      let tx = cellField.sx * 4.6 * u * c.depth;
      let ty = cellField.sy * 3.2 * u * c.depth;
      if (p && !cellField.zoomed && !cellField.focused) {
        const ddx = p.x - c.x;
        const ddy = p.y - c.y;
        const d = Math.hypot(ddx, ddy) || 1;
        const reach = c.r + 20 * u;
        if (d < reach) {
          const k = (1 - d / reach) * 1.7 * u;
          tx += (ddx / d) * k;
          ty += (ddy / d) * k;
        }
      }
      c.ox += (tx - c.ox) * 0.1;
      c.oy += (ty - c.oy) * 0.1;
    }
    const x = c.x + c.dx + c.ox;
    const y = c.y + c.dy + c.oy;
    c.el.style.transform = `translate(${x - c.r}px, ${y - c.r}px)`;
    // 引線：從細胞邊緣斜斜拉出去，往空間比較多的那一邊
    const side = c.side || 1;
    const up = c.up || -1;
    const ex = x + side * c.r * 0.72;
    const ey = y + up * c.r * 0.72;
    const lx = ex + side * 3.5 * u;
    const ly = ey + up * 2.6 * u + (c.labelDy || 0); // 推開後的位置，引線一起拉過去
    c.line.setAttribute('x1', ex.toFixed(1)); c.line.setAttribute('y1', ey.toFixed(1));
    c.line.setAttribute('x2', lx.toFixed(1)); c.line.setAttribute('y2', ly.toFixed(1));
    // 標籤一律留在視野內：靠邊時往內收，不被裁掉
    const tw = c.tw || 60;
    const left = side > 0 ? Math.min(lx + 0.9 * u, cellField.w - tw - 1.2 * u) : Math.max(lx - 0.9 * u - tw, 1.2 * u);
    const top = Math.max(2.6 * u, Math.min(cellField.h - 2.6 * u, ly));
    c.tag.style.transform = `translate(${left.toFixed(1)}px, ${top.toFixed(1)}px) translate(0, -50%)`;
  }
}

// 以細胞自己為中心放大：游標原本在細胞裡，放大後一定還在（放大的細胞更大），不會一拉近就跑掉
function zoomToCell(c) {
  clearTimeout(cellField.hoverTimer);
  if (cellField.focused) return; // 生成中鏡頭固定在測試對象上
  if (cellField.zoomed === c) return;
  cellField.zoomed?.el.classList.remove('is-zoomed');
  cellField.zoomed = c;
  const x = c.x + c.dx + c.ox;
  const y = c.y + c.dy + c.oy;
  const z = Math.max(1.4, Math.min(4, (Math.min(cellField.w, cellField.h) * 0.36) / c.r));
  // 往視野中間挪一點，讓放大的細胞與文字不被邊緣裁掉。挪動量上限 0.9×(z−1)×r：
  // 游標原本離中心不超過 r，挪完後離新中心不超過 r＋0.9(z−1)r，仍小於放大後半徑 z·r，
  // 所以游標一定還在細胞裡，不會一拉近就離開又縮回來
  const R = z * c.r;
  const mx = Math.min(R, cellField.w / 2);
  const my = Math.min(R, cellField.h / 2);
  let sx = Math.max(mx, Math.min(cellField.w - mx, x)) - x;
  let sy = Math.max(my, Math.min(cellField.h - my, y)) - y;
  const limit = 0.9 * (z - 1) * c.r;
  const len = Math.hypot(sx, sy);
  if (len > limit) { sx *= limit / len; sy *= limit / len; }
  c.zx = x + sx; c.zy = y + sy; c.zoom = z;
  $('step2-target-label').style.transform = `translate(${c.zx - z * x}px, ${c.zy - z * y}px) scale(${z})`;
  c.el.classList.add('is-zoomed');
  $('cell-field').classList.add('is-zoomed');
  showCellInfo(c);
}

function showCellInfo(c) {
  const info = $('cell-info');
  const f = c.fn;
  const conds = f.condition_count || 0;
  const sig = f.signature || `${f.name}()`;
  info.innerHTML =
    `<span class="cell-info-sig" title="${escapeHtml(sig)}">${escapeHtml(sig)}</span>` +
    `<span class="cell-info-count">${conds ? `${conds} 個條件` : '沒有判斷條件'}</span>` +
    `<button type="button" class="cell-info-eye" title="在程式碼中查看 ${escapeHtml(f.name)}" aria-label="在程式碼中查看 ${escapeHtml(f.name)}">${EYE_SVG}</button>`;
  info.querySelector('.cell-info-eye').onclick = () => revealFunctionInCode(f.name);
  // 文字框寬度不超過細胞與視野；靠邊時文字框本身再往內收，眼睛位置用 offset 補回細胞邊緣
  const u = cellField.u || 3;
  const iw = Math.min(2 * c.r * c.zoom * 0.78, cellField.w * 0.94);
  const ix = Math.max(iw / 2 + 2.4 * u, Math.min(cellField.w - iw / 2 - 2.4 * u, c.zx));
  info.style.left = `${ix}px`;
  info.style.top = `${c.zy}px`;
  info.style.width = `${iw}px`;
  info.hidden = false;
  // 眼睛放在放大後細胞的邊緣（一半壓在細胞膜上）：游標拉近前一定在原本的細胞範圍內，
  // 放大後的邊緣比那更外面，所以不會一拉近就壓在眼睛上；從細胞裡直接滑過去也不會中途離開
  const R = c.r * c.zoom;
  const eye = info.querySelector('.cell-info-eye');
  let ex = 0;
  let ey = R;
  const m = 5 * u; // 眼睛本身約佔的半徑
  if (c.zy + R + m > cellField.h) ey = c.zy - R - m >= 0 ? -R : 0;
  if (ey === 0) ex = c.zx + R + m <= cellField.w ? R : -R;
  eye.style.left = `calc(50% + ${(ex + c.zx - ix).toFixed(1)}px)`;
  eye.style.top = `calc(50% + ${ey.toFixed(1)}px)`;
}

// 生成時：鏡頭以被選中的細胞為中心一路拉近，直到圓蓋滿整個框；結束時反向拉遠
function setCellFocus(on) {
  if (!cellField) return;
  const stage = $('step2-target-label');
  const field = $('cell-field');
  const c = on ? cellField.cells.get(selectedFunctionName()) : null;
  if (on && !c) on = false;
  if (on === !!cellField.focused) return;
  cellZoomOut();
  clearTimeout(cellField.unfocusTimer);
  if (!on) {
    cellField.focused = null;
    field.classList.remove('is-focused');
    field.classList.add('is-unfocusing');
    stage.style.transform = '';
    cellField.unfocusTimer = setTimeout(() => field.classList.remove('is-unfocusing'), 700);
    return;
  }
  if (!cellField.w) layoutCells();
  cellField.focused = c;
  cellField.focusAt = performance.now();
  field.classList.add('is-focused');
  const x = c.x + c.dx + c.ox;
  const y = c.y + c.dy + c.oy;
  const z = ((Math.hypot(cellField.w, cellField.h) / 2) * 1.04) / c.r;
  stage.style.transform = `translate(${cellField.w / 2 - z * x}px, ${cellField.h / 2 - z * y}px) scale(${z})`;
}

function cellZoomOut() {
  clearTimeout(cellField.hoverTimer);
  if (!cellField.zoomed) return;
  cellField.zoomed.el.classList.remove('is-zoomed');
  cellField.zoomed = null;
  $('step2-target-label').style.transform = '';
  $('cell-field').classList.remove('is-zoomed');
  $('cell-info').hidden = true;
}

function scheduleCellZoomOut() {
  clearTimeout(cellField.hoverTimer);
  cellField.hoverTimer = setTimeout(cellZoomOut, 140);
}

// 插樁：每插一個條件，就有一個標記從畫面前方（使用者這側）沿深度方向沉到細胞上，標上條件編號（例如 D2.c1）。
// 直接依重播狀態的 instrumentedProbes 同步：往前播放會長出新標記，往回拖會移除，不依賴播放過程
var probeMarkers = new Map();
function renderCellProbes(state) {
  const layer = document.getElementById('cell-probes');
  if (!layer || !probeMarkers) return; // 載入初期可能先被呼叫
  const probes = state?.instrumentedProbes || [];
  const ids = new Set(probes.map((p) => p.condition_id));
  for (const [id, el] of probeMarkers) {
    if (!ids.has(id)) { el.remove(); probeMarkers.delete(id); }
  }
  const total = Math.max(probes.length, state?.instrumentationTotal || 0, 1);
  const place = probePlacer();
  probes.forEach((p, i) => {
    const id = p.condition_id;
    if (!id) return;
    let el = probeMarkers.get(id);
    if (!el) {
      el = document.createElement('div');
      el.className = 'cell-probe is-dropping';
      el.innerHTML = `<span class="cell-probe-dot"></span>`
        + `<span class="cell-probe-id">${escapeHtml(id)}<span class="cell-probe-dir"></span></span>`
        + `<span class="cell-probe-lights"><i data-dir="T2F" title="True → False"></i><i data-dir="F2T" title="False → True"></i></span>`;
      el.addEventListener('animationend', (e) => { if (e.animationName === 'probeRipple') el.classList.remove('is-dropping'); });
      layer.appendChild(el);
      probeMarkers.set(id, el);
    }
    el.title = p.expression ? `${id} · ${p.expression}` : id;
    el.dataset.cid = id;
    // 位置照條件在函式裡的實際位置：上下＝第幾行、左右＝在那一行的第幾欄（相對函式最長的一行）。
    // 找不到位置時才退回向日葵螺旋平均排列。都用框的百分比／cqmin，跟著框縮放
    const pos = place(p);
    el.dataset.line = pos ? pos.line : '';
    if (pos) {
      el.style.left = `${(10 + pos.x * 80).toFixed(2)}%`;
      el.style.top = `${(22 + pos.y * 64).toFixed(2)}%`; // 上方留空間給站在窗口上的兔子
    } else {
      const r = Math.sqrt((i + 0.5) / total) * 34;
      const a = i * 2.39996;
      el.style.left = `calc(50% + ${(Math.cos(a) * r).toFixed(2)}cqmin)`;
      el.style.top = `calc(46% + ${(Math.sin(a) * r).toFixed(2)}cqmin)`;
    }
  });
  decorateCellProbes(state);
  renderCellBunnies(state);
}

// 窗口上的狀態：正在處理的缺口發亮（標籤補上方向）；兩個小燈＝T→F／F→T 是否已覆蓋。
function decorateCellProbes(state) {
  const active = state?.obligations?.[state?.activeObligationId];
  for (const [cid, el] of probeMarkers) {
    const isTarget = (!!active && active.condition_id === cid && state.runStatus !== 'completed' && !state.loopB.started)
      || runningMutant(state)?.condition_id === cid; // 變異回饋：被改的那個條件
    el.classList.toggle('is-target', isTarget);
    el.querySelector('.cell-probe-dir').innerHTML = ''; // 細胞上不標方向（T→F／F→T），右邊矩陣已有
    el.querySelectorAll('.cell-probe-lights i').forEach((light) => {
      const o = state.obligations[`${cid}_${light.dataset.dir}`];
      light.className = o ? `is-${o.status}` : '';
    });
  }
}

// 兔子＝測試案例（目前用 PNG 佔位，之後換成帶影格序列的 XML 動畫）。
// 出生在細胞邊緣 → 照實際執行經過的行依序跳過窗口 → 有促成覆蓋的留在那個窗口旁，其他的離開。
// 往前一格播放時才演跳躍過程；拖動進度條時直接放到該在的位置
var bunnyEls = new Map();

// 兔子序列圖：assets/Bun.png＋Bun.xml（Sparrow 格式：每格從 450×450 的畫框裁出，frameX/Y 是裁切後的位移）。
// 三個動作：idle 待機（循環）、walk 走路（循環）、in 入場（播一次後轉待機）；24 fps
var BUN_FPS = 30;
var bunAtlas = null;
(function loadBunAtlas() {
  fetch('assets/Bun.xml').then((r) => r.text()).then((txt) => {
    const doc = new DOMParser().parseFromString(txt, 'application/xml');
    const file = doc.documentElement.getAttribute('imagePath') || 'Bun.png';
    const anims = {};
    doc.querySelectorAll('SubTexture').forEach((n) => {
      const m = /^Bun\s+(\w+?)(\d+)$/.exec(n.getAttribute('name') || '');
      if (!m) return;
      const num = (a) => Number(n.getAttribute(a) || 0);
      (anims[m[1].toLowerCase()] ||= []).push({ i:Number(m[2]), x:num('x'), y:num('y'), w:num('width'), h:num('height'),
        fx:num('frameX'), fy:num('frameY'), fw:num('frameWidth') || num('width'), fh:num('frameHeight') || num('height') });
    });
    Object.values(anims).forEach((list) => list.sort((a, b) => a.i - b.i));
    const sheet = new Image();
    sheet.onload = () => {
      bunAtlas = { url:`assets/${file}`, W:sheet.naturalWidth, H:sheet.naturalHeight, anims };
      requestAnimationFrame(bunTick);
    };
    sheet.src = `assets/${file}`;
  }).catch(() => {});
})();
function bunAnimDuration(name) {
  const list = bunAtlas?.anims[name];
  return list ? (list.length / BUN_FPS) * 1000 : 0;
}
function setBunAnim(el, name, opts = {}) {
  const loop = opts.loop !== false;
  if (loop && el._anim?.name === name) return;
  el._anim = { name, loop, t0:performance.now() };
  el._fi = null;
  drawBunFrame(el, el._anim.t0);
}
function drawBunFrame(el, now) {
  const a = el._anim;
  if (!a || !bunAtlas) return;
  const list = bunAtlas.anims[a.name];
  if (!list?.length) return;
  let k = cellReduceMotion?.matches ? (a.loop ? 0 : list.length) : Math.max(0, Math.floor(((now - a.t0) * BUN_FPS) / 1000)); // rAF 的時間戳可能比 t0 早一點
  if (!a.loop && k >= list.length) { el._anim = null; setBunAnim(el, 'idle'); return; }
  k %= list.length;
  if (el._fi === k) return;
  el._fi = k;
  const f = list[k];
  const { W, H } = bunAtlas;
  const pct = (v) => `${(v * 100).toFixed(3)}%`;
  const i = el._bunI || (el._bunI = el.querySelector('.bun i'));
  i.style.cssText = `left:${pct(-f.fx / f.fw)};top:${pct(-f.fy / f.fh)};width:${pct(f.w / f.fw)};height:${pct(f.h / f.fh)};`
    + `background-image:url(${bunAtlas.url});background-size:${pct(W / f.w)} ${pct(H / f.h)};`
    + `background-position:${W > f.w ? pct(f.x / (W - f.w)) : '0%'} ${H > f.h ? pct(f.y / (H - f.h)) : '0%'}`;
}
// 兔子位置字串（例如 calc(42% + 6cqmin)）換成框內的 x 像素，只用來判斷往左還是往右走
function bunnyX(v) {
  const layer = document.getElementById('cell-bunnies');
  const w = layer?.clientWidth || 0;
  const cq = Math.min(w, layer?.clientHeight || 0) / 100;
  let x = 0;
  const p = /(-?[\d.]+)%/.exec(v || '');
  if (p) x += (parseFloat(p[1]) / 100) * w;
  for (const m of String(v || '').matchAll(/([+-])\s*(-?[\d.]+)cqmin/g)) x += (m[1] === '-' ? -1 : 1) * parseFloat(m[2]) * cq;
  return x;
}
function bunTick(now) {
  requestAnimationFrame(bunTick);
  if (document.hidden) return;
  document.querySelectorAll('.cell-bunny, .page-loading-bun').forEach((el) => drawBunFrame(el, now));
}
var bunnyLastSeq = 0;
function bunnySpawn(t) {
  const a = (t.born || 0) * 2.39996;
  return { left: `${(50 + Math.cos(a) * 44).toFixed(2)}%`, top: `${(52 + Math.sin(a) * 40).toFixed(2)}%` };
}
// 這個測試案例經過的條件（依插樁順序）：有逐條件紀錄就照紀錄；沒有（即時執行中）才用行號推——
// 判斷式寫成多行時引擎只回報第一行，所以只要碰到某個判斷式的任一行，就算經過該判斷式的所有條件（D1.c1～D1.c5 同屬 D1）
function testConditionIds(t) {
  if (t.conds) return t.conds.map((c) => c.condition_id);
  if (!t.lines) return [];
  const decisions = new Set();
  for (const [cid, m] of probeMarkers) {
    if (m.dataset.line && t.lines.includes(Number(m.dataset.line))) decisions.add(cid.split('.')[0]);
  }
  return [...probeMarkers.keys()].filter((cid) => decisions.has(cid.split('.')[0]));
}
function bunnyPath(t) {
  return testConditionIds(t).map((cid) => probeMarkers.get(cid)).filter(Boolean)
    .map((m) => ({ left: m.style.left, top: m.style.top, cid: m.dataset.cid }));
}
// 殺死變異的小標記：既有測試殺死的、變異回饋補上的都用同一個
function setBunnyKillMark(el, kills) {
  let mark = el.querySelector('.cell-bunny-kill');
  if (!kills || !kills.length) { if (mark) mark.remove(); return; }
  if (!mark) {
    mark = document.createElement('span');
    mark.className = 'cell-bunny-kill';
    mark.textContent = '★';
    el.appendChild(mark);
  }
  el.title += `${el.title ? '\n' : ''}殺死變異 ${kills.join('、')}`;
}
function pulseBunny(el, cls) {
  markVizBusy(cls === 'is-killing' ? 600 : 240);
  el.classList.remove(cls);
  void el.offsetWidth;
  el.classList.add(cls);
  // 只認兔子圖本身的動畫結束（標記彈出的動畫也會冒泡上來）
  const done = (e) => {
    if (e.target !== el && !e.target.classList.contains('bun')) return;
    el.classList.remove(cls);
    el.removeEventListener('animationend', done);
  };
  el.addEventListener('animationend', done);
}

// 狙擊：沒殺死變異的候選兔子。鏡頭以牠為中心拉近、四周變暗、準心鎖定，開槍後往後倒下消失
var snipe = { timers:[], el:null };
function cancelSnipe() {
  snipe.timers.forEach(clearTimeout);
  snipe.timers = [];
  $('cell-field').classList.remove('is-sniping', 'is-snipe-fire');
  if (snipe.el) { snipe.el.remove(); snipe.el = null; }
}
function snipeBunny(el) {
  cancelSnipe();
  markVizBusy(1500);
  const field = $('cell-field');
  snipe.el = el;
  el._sniping = true;
  el.classList.remove('is-hopping');
  setBunAnim(el, 'idle');
  field.style.setProperty('--snipe-x', el.style.left);
  field.style.setProperty('--snipe-y', `calc(${el.style.top} - 7.5cqmin)`);
  void field.offsetWidth;
  field.classList.add('is-sniping');
  const later = (fn, ms) => snipe.timers.push(setTimeout(fn, ms));
  later(() => field.classList.add('is-snipe-fire'), 760);
  later(() => el.classList.add('is-shot'), 800);
  later(() => field.classList.remove('is-sniping', 'is-snipe-fire'), 1450);
  later(() => { if (snipe.el === el) snipe.el = null; el.remove(); }, 1500);
}

function renderCellBunnies(state) {
  const layer = document.getElementById('cell-bunnies');
  if (!layer || !bunnyEls) return;
  const tests = state?.tests || [];
  const seq = state?.lastSequence || 0;
  const stepForward = seq === bunnyLastSeq + 1;
  bunnyLastSeq = seq;
  if (!stepForward) { cancelSnipe(); vizAnimBusyUntil = 0; }
  const lb = state?.loopB || {};
  // 條件標記上方的座位：殺死變異的兔子坐這裡（沒有 True／False 方向）
  const aboveSeat = (cid) => {
    const m = probeMarkers.get(cid);
    if (!m) return null;
    const n = seatCount.get(`${cid}|up`) || 0;
    seatCount.set(`${cid}|up`, n + 1);
    const dx = n === 0 ? 0 : (n % 2 ? 1 : -1) * Math.ceil(n / 2) * 9;
    return { left: `calc(${m.style.left} + ${dx}cqmin)`, top: `calc(${m.style.top} - 6cqmin)` };
  };
  // 這隻兔子這一步要做的小動作：被點名（既有測試檢查變異）、點到牠剛好殺死變異
  const react = (el, t) => {
    if (!stepForward) return;
    if (t.killSeq === seq) pulseBunny(el, 'is-killing');
    else if (lb.checkSeq === seq && lb.checkKey === t.key) pulseBunny(el, 'is-checking');
  };
  const current = state?.lastTestKey;
  const seatCount = new Map();
  let pendingCount = 0;
  const keep = new Set();
  const bunnyAt = (seatKey, t, spawn, opts = {}) => {
    let el = bunnyEls.get(seatKey);
    // 剛立功的兔子：沿用場上正在跑的那一隻（改掛到座位上），不要讓牠消失、另一隻憑空坐下
    if (!el && seatKey !== t.key && bunnyEls.has(t.key) && !keep.has(t.key)) {
      el = bunnyEls.get(t.key);
      bunnyEls.delete(t.key);
      bunnyEls.set(seatKey, el);
    }
    if (!el) {
      el = document.createElement('div');
      el.className = 'cell-bunny';
      el.innerHTML = '<div class="bun"><i></i></div>';
      el.style.left = spawn.left; el.style.top = spawn.top;
      layer.appendChild(el);
      void el.offsetWidth; // 先落在出生點，下一步的移動才有過場
      bunnyEls.set(seatKey, el);
      // 往前播放時新出生的先演入場，演完才開始走；拖動進度條時直接待機
      if (stepForward && !opts.noEnter && !cellReduceMotion?.matches && bunAnimDuration('in')) {
        setBunAnim(el, 'in', { loop:false });
        el._enterUntil = performance.now() + bunAnimDuration('in');
        markVizBusy(bunAnimDuration('in'));
      } else setBunAnim(el, 'idle');
    }
    el.title = Object.entries(t.inputs || {}).filter(([k]) => !k.startsWith('_')).map(([k, v]) => `${k} = ${v}`).join('\n');
    el.classList.toggle('is-synth', t.source === 'synth');
    el.classList.toggle('is-random', t.source === 'random');
    el.classList.toggle('is-loopb', t.source === 'loopb');
    keep.add(seatKey);
    return el;
  };
  // 跳躍：一格一格跳過經過的窗口，最後到目的地。跳一輪比事件間隔長，
  // 所以往前播放時後面的事件不打斷正在跳的兔子，只改牠最後要去的地方；拖動進度條（非往前一格）才直接就位
  // 目的地有沒有變：比對上一次交代的目的地字串，不能直接比 el.style.left——
  // 瀏覽器存回來的值會被正規化（6.0cqmin → 6cqmin、42.00% → 42%），永遠對不上，坐著的兔子每一步都會原地再走一次
  const destKey = (d) => `${d.left}|${d.top}`;
  const movesTo = (el, dest) => el._destKey !== destKey(dest);
  const place = (el, dest, hopPath) => {
    el._destKey = destKey(dest);
    if (hopPath && hopPath.length) {
      clearTimeout(el._hop);
      el._stops = [...hopPath, dest];
      const hop = () => {
        el.classList.add('is-hopping');
        setBunAnim(el, 'walk');
        const s = el._stops.shift();
        // 轉向：圖本身面向左；往右走時翻面，左右幾乎沒動就維持原本的方向
        const dx = bunnyX(s.left) - bunnyX(el.style.left);
        if (Math.abs(dx) > 1) el.style.setProperty('--face', dx > 0 ? -1 : 1);
        el.style.left = s.left; el.style.top = s.top;
        if (el._stops.length) { el._hop = setTimeout(hop, 230); return; }
        el._hop = setTimeout(() => {
          el._hop = null;
          el.classList.remove('is-hopping');
          el.style.removeProperty('--face'); // 停下後回到座位的朝向（面向條件標記）
          setBunAnim(el, 'idle');
          if (el._afterHop) el._afterHop();
        }, 260);
      };
      // 還在演入場的：演完再出發（期間後面的事件一樣只改終點）
      const wait = Math.max(0, (el._enterUntil || 0) - performance.now());
      if (stepForward) markVizBusy(wait + hopPath.length * 230 + 260);
      if (wait) el._hop = setTimeout(hop, wait); else hop();
    } else if (stepForward && el._hop) {
      if (el._stops.length) el._stops[el._stops.length - 1] = dest;
      else { el.style.left = dest.left; el.style.top = dest.top; }
    } else {
      clearTimeout(el._hop); el._hop = null; el._stops = [];
      el.classList.remove('is-hopping');
      el.style.removeProperty('--face');
      if (el._anim?.name === 'walk' || (el._anim && !stepForward)) setBunAnim(el, 'idle');
      el.style.left = dest.left; el.style.top = dest.top;
    }
  };
  tests.forEach((t) => {
    if (lb.started) return; // 變異測試階段：藍兔子（Loop A 的測試案例）全部收起來，只留橘兔子
    const spawn = bunnySpawn(t);
    const justRan = stepForward && t.ranAt === seq;
    // 促成覆蓋的兔子：它覆蓋了幾個條件，就在每個條件的窗口旁各坐一隻（同一組資料，滑過顯示的輸入相同）
    // 只坐「最近一次配對成功那一輪」配到的缺口；更早的配對要看就滑過條件標記
    const cids = [...new Set(t.covered.filter((id) => state.obligations[id]?.coveredRound === state.lastPairRound)
      .map((id) => state.obligations[id]?.condition_id).filter((cid) => probeMarkers.has(cid)))];
    if (cids.length) {
      cids.forEach((cid, i) => {
        const m = probeMarkers.get(cid);
        // 座位照配對裡的角色：這個條件為 True 的坐右邊、False 的坐左邊，面對面；兩邊各自往外排。
        // 角色不明（即時執行、還沒有逐條件紀錄）時，Z3 合成的放左邊
        const role = t.roles?.[cid];
        const side = role === 'T' ? 1 : role === 'F' ? -1 : t.source === 'synth' ? -1 : 1;
        const n = seatCount.get(`${cid}|${side}`) || 0;
        seatCount.set(`${cid}|${side}`, n + 1);
        const dest = { left: `calc(${m.style.left} + ${(side * (6 + n * 5)).toFixed(1)}cqmin)`, top: `calc(${m.style.top} - 1cqmin)` };
        // 配對成立：從原本等待的位置走到條件兩側附著；之前已離場的舊案例就在座位旁重新出現（相遇）
        const el = bunnyAt(`${t.key}|${cid}`, t, dest);
        el.classList.add('is-kept');
        el.classList.remove('is-waiting');
        el.classList.toggle('is-left', side < 0);
        place(el, dest, stepForward && movesTo(el, dest) ? [dest] : null);
        setBunnyKillMark(el, t.kills);
        react(el, t);
      });
      return;
    }
    // 沒坐在配對位置、但殺死了變異的既有測試：坐到那個變異的條件上方
    const killCid = (t.kills || []).map((id) => lb.mutants?.[id]?.condition_id).find((cid) => probeMarkers.has(cid));
    if (killCid) {
      const dest = aboveSeat(killCid);
      const el = bunnyAt(`${t.key}|kill`, t, dest);
      el.classList.add('is-kept');
      el.classList.remove('is-left');
      place(el, dest, null);
      setBunnyKillMark(el, t.kills);
      react(el, t);
      return;
    }
    // 還沒促成覆蓋的：跑完後留在場上，等這一輪的配對結果確認（coverage_updated）才離場；
    // 剛生成、還沒執行的那一隻在出生點等
    const pending = t.ranAt != null && t.ranAt > (state.pairCheckSeq ?? -1);
    if (!pending && !(t.key === current && t.ranAt == null)) return;
    const k = pendingCount++;
    // 去哪裡等：LLM 案例直接走到這一輪的目標條件旁；Z3 對照案例從它身上分裂出來，停在另一側；
    // 隨機案例沒有特定目標，在細胞周圍漂著等
    const tcid = t.source !== 'random' ? state.obligations[t.target]?.condition_id : null;
    const tm = tcid ? probeMarkers.get(tcid) : null;
    let dest;
    let from = spawn;
    let opts = {};
    if (t.ranAt == null) dest = spawn; // 剛生成、還沒執行：在入口等
    else if (tm) {
      const dx = (t.source === 'synth' ? -5 : 5) + (k > 1 ? (k - 1) * 4 : 0);
      dest = { left: `calc(${tm.style.left} + ${dx}cqmin)`, top: `calc(${tm.style.top} - 6cqmin)` };
      const parentEl = t.source === 'synth' && t.parentKey ? bunnyEls.get(t.parentKey) : null;
      if (parentEl) { from = { left: parentEl.style.left, top: parentEl.style.top }; opts = { noEnter: true }; }
    } else {
      const a = (t.born || 0) * 2.39996;
      dest = { left: `${(50 + Math.cos(a) * 30).toFixed(2)}%`, top: `${(52 + Math.sin(a) * 28).toFixed(2)}%` };
    }
    const isNew = !bunnyEls.has(t.key);
    const el = bunnyAt(t.key, t, from, opts);
    el.classList.remove('is-kept', 'is-left');
    el.classList.add('is-waiting');
    if (isNew && opts.noEnter && stepForward) {
      // 分裂：從母體身上長出來，長好才往另一側移動
      pulseBunny(el, 'is-dividing');
      el._enterUntil = performance.now() + 450;
      markVizBusy(450);
    }
    place(el, dest, justRan && movesTo(el, dest) ? [dest] : null);
  });
  // 變異回饋的候選兔子（另一種顏色）：從邊緣出生、沿路線跳到被改的條件上方。
  // 殺死了就留下並加標記；沒殺死就被狙擊倒下（只在剛評估完的那一步演，之後就不在場上）
  (state?.lbTests || []).forEach((t) => {
    const justMissed = stepForward && t.status === 'missed' && t.resolvedAt === seq;
    if (t.status === 'missed' && !justMissed) return;
    const spawn = bunnySpawn(t);
    const path = bunnyPath(t);
    const justRan = stepForward && t.ranAt === seq;
    // 還在評估（或正被狙擊）的候選：同一個變異的候選輪流停在條件上方偏左、偏右，
    // 下一隻不會走到上一隻被打倒的位置；殺死變異留下的才去正式座位
    let dest;
    if (t.status === 'kept') dest = (t.cid && aboveSeat(t.cid)) || spawn;
    else {
      const m = t.cid && probeMarkers.get(t.cid);
      const k = state.lbTests.filter((x) => x.mutantId === t.mutantId).indexOf(t);
      dest = m ? { left: `calc(${m.style.left} + ${k % 2 ? 6 : -6}cqmin)`, top: `calc(${m.style.top} - 6cqmin)` } : spawn;
    }
    const el = bunnyAt(t.key, t, justRan && path.length ? spawn : dest);
    el.classList.toggle('is-kept', t.status === 'kept');
    el.classList.remove('is-left');
    setBunnyKillMark(el, t.kills);
    if (justMissed) {
      if (!el._sniping) {
        const shoot = () => { el._afterHop = null; snipeBunny(el); };
        if (el._hop) el._afterHop = shoot; else shoot();
      }
      return;
    }
    place(el, dest, justRan && path.length ? path : null);
    // 裂痕在這隻抵達被改的條件時才延展：記下預計抵達時間（入場剩餘＋沿路線每格 230ms＋停穩 260ms）
    if (justRan) {
      const enter = Math.max(0, (el._enterUntil || 0) - performance.now());
      crackArrival = { mid: t.mutantId, at: performance.now() + enter + (path.length ? path.length * 230 + 260 : 0) };
    }
  });
  for (const [key, el] of bunnyEls) {
    if (keep.has(key)) continue;
    bunnyEls.delete(key);
    if (el._sniping || (stepForward && el._afterHop && el.classList.contains('is-loopb') && !el.classList.contains('is-kept'))) {
      // 正在被狙擊（或跳完就要被狙擊）的：讓狙擊演完，牠自己會移除
      if (!stepForward) { clearTimeout(el._hop); el.remove(); }
      continue;
    }
    const failed = stepForward && !el.classList.contains('is-kept') && !el.classList.contains('is-loopb');
    const leave = () => {
      el.classList.add('is-leaving');
      if (failed) el.classList.add('is-failed');
      setTimeout(() => el.remove(), failed ? 750 : 400);
    };
    // 還在跳的先讓牠跳完再離開（被下一隻取代時不會半路消失）
    if (stepForward && el._hop) el._afterHop = leave;
    else { clearTimeout(el._hop); el._hop = null; leave(); }
  }
  if (hoverPairCid) showHoverPair(hoverPairCid); // 播放中滑著的標記：配對有變就跟著更新
}

// 滑過條件標記：把這個條件的配對（True 右、False 左）暫時叫出來；離開就收回。
// 跟場上的兔子分開管理，不會打斷正在播的跳躍、狙擊
var hoverPairCid = null;
var hoverPairEls = [];
function clearHoverPair() {
  hoverPairEls.forEach((el) => el.remove());
  hoverPairEls = [];
}
function showHoverPair(cid) {
  clearHoverPair();
  hoverPairCid = cid;
  const state = vizReplay?.state;
  const m = probeMarkers.get(cid);
  const layer = document.getElementById('cell-bunnies');
  if (!state || !m || !layer) return;
  [['F2T', 1], ['T2F', -1]].forEach(([dir, side]) => {
    const oid = `${cid}_${dir}`;
    if (state.obligations[oid]?.status !== 'covered') return;
    const t = state.tests.find((x) => x.covered.includes(oid));
    if (!t || bunnyEls.has(`${t.key}|${cid}`)) return; // 已經坐在場上的不重複
    const el = document.createElement('div');
    el.className = 'cell-bunny is-kept is-hover-pair';
    el.classList.toggle('is-left', side < 0);
    el.classList.toggle('is-synth', t.source === 'synth');
    el.classList.toggle('is-random', t.source === 'random');
    el.innerHTML = '<div class="bun"><i></i></div>';
    el.style.left = `calc(${m.style.left} + ${side * 6}cqmin)`;
    el.style.top = `calc(${m.style.top} - 1cqmin)`;
    el.title = Object.entries(t.inputs || {}).filter(([k]) => !k.startsWith('_')).map(([k, v]) => `${k} = ${v}`).join('\n');
    setBunnyKillMark(el, t.kills);
    layer.appendChild(el);
    setBunAnim(el, 'idle');
    hoverPairEls.push(el);
  });
  // 既有測試就殺死了這個條件上的變異：殺手（帶星星）坐在標記上方
  const mutants = state.loopB?.mutants || {};
  state.tests.filter((t) => (t.kills || []).some((id) => mutants[id]?.condition_id === cid)).forEach((t, n) => {
    if (bunnyEls.has(`${t.key}|kill`)) return;
    const el = document.createElement('div');
    el.className = 'cell-bunny is-kept is-hover-pair';
    el.classList.toggle('is-synth', t.source === 'synth');
    el.classList.toggle('is-random', t.source === 'random');
    el.innerHTML = '<div class="bun"><i></i></div>';
    el.style.left = `calc(${m.style.left} + ${n === 0 ? 0 : (n % 2 ? 1 : -1) * Math.ceil(n / 2) * 9}cqmin)`;
    el.style.top = `calc(${m.style.top} - 6cqmin)`;
    el.title = Object.entries(t.inputs || {}).filter(([k]) => !k.startsWith('_')).map(([k, v]) => `${k} = ${v}`).join('\n');
    setBunnyKillMark(el, t.kills);
    layer.appendChild(el);
    setBunAnim(el, 'idle');
    hoverPairEls.push(el);
  });
}
$('cell-probes').addEventListener('pointerover', (e) => {
  const probe = e.target.closest('.cell-probe');
  if (probe && probe.dataset.cid !== hoverPairCid) showHoverPair(probe.dataset.cid);
});
$('cell-probes').addEventListener('pointerout', (e) => {
  const probe = e.target.closest('.cell-probe');
  if (probe && !probe.contains(e.relatedTarget)) { hoverPairCid = null; clearHoverPair(); }
});

// 回傳 (probe) => {x, y}（0～1）。
// 上下：用條件的行號重新映射——整次執行裡第一個條件所在行＝0、最後一個＝1（例如第 18～36 行對應框的 0～1），
// 不是直接用它在函式裡的高度；全部在同一行時放中間。左右：條件在那一行的欄位，相對函式最長的一行。
// 範圍取整次執行的所有插樁事件（不只目前播到的），標記落下後不會因為後面的條件出現而移位。
// 引擎事件帶 line_no／col_offset／col_end；舊紀錄或假資料沒有時，用條件文字在原始碼裡找
function probePlacer() {
  const source = lockedSourceCode || '';
  const name = analyzeResult?.functions?.[selectedFuncIdx]?.name;
  const range = name ? findFunctionLineRange(source, name) : null;
  if (!range) return () => null;
  const lines = source.split('\n');
  const width = Math.max(1, ...lines.slice(range.start, range.end + 1).map((l) => l.trimEnd().length));
  let body = range.start; // 函式簽名之後（參數名稱也會出現在 def 那一行）
  while (body < range.end && !/:\s*(#.*)?$/.test(lines[body])) body++;
  const locate = (p) => {
    let line = Number.isFinite(p.line_no) ? p.line_no - 1 : -1;
    let c0 = Number.isFinite(p.col_offset) ? p.col_offset : -1;
    let c1 = Number.isFinite(p.col_end) ? p.col_end : -1;
    if (line < range.start || line > range.end || c0 < 0) {
      line = -1;
      const expr = (p.expression || '').trim();
      for (let i = body + 1; expr && i <= range.end; i++) {
        const at = lines[i].indexOf(expr);
        if (at >= 0) { line = i; c0 = at; c1 = at + expr.length; break; }
      }
      if (line < 0) return null;
    }
    return { line, col: (c0 + Math.max(c0, c1)) / 2 };
  };
  const all = (vizReplay?.events || [])
    .filter((e) => e.type === 'condition_instrumented')
    .map((e) => locate(e.payload || {}))
    .filter(Boolean);
  const minLine = all.length ? Math.min(...all.map((q) => q.line)) : range.start;
  const maxLine = all.length ? Math.max(...all.map((q) => q.line)) : range.end;
  return (p) => {
    const q = locate(p);
    if (!q) return null;
    return {
      x: Math.min(1, q.col / width),
      y: maxLine > minLine ? (q.line - minLine) / (maxLine - minLine) : 0.5,
      line: q.line + 1, // 1 起算，跟引擎回報的 executed_lines 一致
    };
  };
}

// 生成中細胞上的小提示：沿用原本流程圖下方那行說明（Loop A／Loop B 各一行），流程圖本身已拿掉
var vizStepDetail = '';
function updateCellHint() {
  const src = currentStep === 4.5 ? $('viz-loopb-caption') : $('viz-pipeline-caption');
  let text = currentStep === 4 && vizStepDetail ? vizStepDetail : (src?.textContent || '');
  // 變異回饋：處理中的變異體把嘗試次數接在階段說明前面，例如「第 1/3 次嘗試・生成候選」
  const lb = currentStep === 4.5 ? vizReplay?.state?.loopB : null;
  const am = lb?.activeMutantId ? lb.mutants[lb.activeMutantId] : null;
  if (am && am.status === 'running' && am.attempts) text = `第 ${am.attempts}/${am.maxAttempts || '?'} 次嘗試・${text}`;
  const hint = $('cell-hint');
  hint.textContent = (currentStep === 4 || currentStep === 4.5) ? text : '';
  hint.title = hint.textContent;
}
['viz-pipeline-caption', 'viz-loopb-caption'].forEach((id) => {
  new MutationObserver(updateCellHint).observe($(id), { childList: true, characterData: true, subtree: true });
});

$('cell-field').addEventListener('pointerover', (e) => {
  if (cellField.focused) return;
  if (e.target.closest('.cell-info')) { clearTimeout(cellField.hoverTimer); return; }
  const el = e.target.closest('.cell');
  const c = el ? [...cellField.cells.values()].find((x) => x.el === el) : null;
  // 滑過被選中的細胞：左邊鎖定範圍外框發亮
  $('func-highlight-locked').querySelector('.band')?.classList.toggle('is-hot', !!c && el.classList.contains('is-selected'));
  if (!c) { scheduleCellZoomOut(); return; }
  clearTimeout(cellField.hoverTimer);
  if (c !== cellField.zoomed) cellField.hoverTimer = setTimeout(() => zoomToCell(c), 150);
});
$('cell-field').addEventListener('pointermove', (e) => {
  const r = e.currentTarget.getBoundingClientRect();
  const nx = (e.clientX - r.left) / r.width - 0.5;
  const ny = (e.clientY - r.top) / r.height - 0.5;
  cellField.pointer = { x: e.clientX - r.left, y: e.clientY - r.top, nx, ny };
  e.currentTarget.style.setProperty('--px', nx.toFixed(3));
  e.currentTarget.style.setProperty('--py', ny.toFixed(3));
});
$('cell-field').addEventListener('pointerleave', (e) => {
  cellField.pointer = null;
  e.currentTarget.style.setProperty('--px', '0');
  e.currentTarget.style.setProperty('--py', '0');
  $('func-highlight-locked').querySelector('.band')?.classList.remove('is-hot');
  scheduleCellZoomOut();
});

function revealFunctionInCode(name) {
  setTestScreenFocus('code');
  const locked = !$('code-pane-locked').classList.contains('hidden');
  const ta = locked ? $('source-code-locked') : $('source-code');
  const range = findFunctionLineRange(ta.value, name);
  if (!range) return;
  let line = range.start;
  while (line < range.end && !/^\s*def\s/.test(ta.value.split('\n')[line])) line++;
  const cs = getComputedStyle(locked ? $('code-highlight-locked') : $('code-highlight'));
  const top = Math.max(0, parseFloat(cs.paddingTop) + line * parseFloat(cs.lineHeight) - ta.clientHeight / 3);
  if (locked) {
    setLockedScrollTop(top);
    repositionLockedHighlightBand();
    positionLockedFuncSlots();
  } else {
    ta.scrollTop = top;
    syncCodeScroll();
    positionFuncSlots();
  }
}

function renderConfigStep() {
  const fn = analyzeResult.functions[selectedFuncIdx];
  renderTargetList();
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
  syncReqPickerLabels();
  renderParsedRequirements({ fromInput: true });
});

// ── 需求頁的狀態提示：依需求欄的狀態決定要說什麼、提供哪個動作 ──
var reqParsedText; // 上次解析時的需求文字（var 且不給初值：renderParsedRequirements 可能比這裡先執行）
var reqError;
var reqBusy;

function setReqStatus(text, { actions = [], mood = '' } = {}) {
  const status = $('req-status');
  status.textContent = text;
  status.className = mood ? `is-${mood}` : '';
  ['btn-req-template', 'btn-req-discard'].forEach((id) => {
    $(id).hidden = !actions.includes(id);
  });
  // 解析按鈕一直都在：不能送出時變灰，滑過去看原因（就是左邊的狀態文字）
  const send = $('btn-suggest-params');
  const canSend = actions.includes('btn-suggest-params');
  send.hidden = false;
  send.disabled = !canSend;
  send.title = canSend ? '把需求送給 AI 解析，並填入輸入範圍' : (text || '目前不能解析');
}

function renderReqStatus() {
  if (!$('req-status') || reqBusy || reqPreview) return;
  const text = $('domain-context').value.trim();
  const hasTarget = !!analyzeResult && !!lockedSourceCode;
  if (reqError) {
    setReqStatus(reqError, { actions: text ? ['btn-suggest-params'] : ['btn-req-template'], mood: 'error' });
  } else if (!hasTarget) {
    setReqStatus(text ? '選好要測試的函式後，就能解析需求、填入輸入範圍。' : '選好要測試的函式後，可以依參數列出項目。');
  } else if (!text) {
    setReqStatus('還沒有需求。', { actions: ['btn-req-template'] });
  } else if (parsedRequirements.length && text === reqParsedText) {
    const amb = requirementAmbiguities.length ? `，${requirementAmbiguities.length} 處需要確認` : '';
    setReqStatus(`已解析 ${parsedRequirements.length} 條需求${amb}，輸入範圍已填入。`, { mood: 'done' });
  } else if (parsedRequirements.length) {
    setReqStatus('需求改過了，要重新解析嗎？', { actions: ['btn-suggest-params'] });
  } else if (/＿/.test(text)) {
    setReqStatus('把＿＿＿的地方填完再解析。', { actions: ['btn-suggest-params'] });
  } else {
    setReqStatus('', { actions: ['btn-suggest-params'] });
  }
}

const PARAM_TYPE_WORDS = { int: '整數', float: '小數', bool: '布林' };

// 只依參數名稱與型別列出「要寫清楚的項目」，不讀函式實作：需求必須來自使用者，
// 從實作反推的需求只會讓測試去驗證程式「做了什麼」，而不是「該做什麼」。
function buildRequirementTemplate() {
  const fn = analyzeResult.functions[selectedFuncIdx];
  const lines = Object.entries(fn.param_types || {}).map(([name, typ]) => (
    typ === 'bool'
      ? `${name}（布林）：代表＿＿＿。`
      : `${name}（${PARAM_TYPE_WORDS[typ] || typ}）：代表＿＿＿，有效範圍為 ＿ 到 ＿。`
  ));
  lines.push('在什麼情況下，結果應該是什麼：＿＿＿。');
  lines.push('其他情況：＿＿＿。');
  return lines.join('\n');
}

$('btn-req-template').onclick = () => {
  if (!analyzeResult || !lockedSourceCode) return;
  const area = $('domain-context');
  const draft = buildRequirementTemplate();
  area.value = area.value.trim() ? `${area.value.trimEnd()}\n${draft}` : draft;
  area.dispatchEvent(new Event('input'));
  area.focus();
  const first = area.value.indexOf('＿');
  if (first >= 0) area.setSelectionRange(first, area.value.indexOf('。', first) >= 0 ? area.value.indexOf('。', first) : first + 3);
  setReqStatus('已依參數列出項目，把＿＿＿填上需求。');
};
$('btn-open-req').onclick = () => {
  setTestScreenFocus('code');
  openNotebook('requirements');
  setTimeout(() => $('domain-context').focus({ preventScroll: true }), 350);
};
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
  // 「非參數」標誌已移除；說明改放在名稱的滑鼠提示
  const freeVarTitle = isFreeVar ? ' title="函式簽名沒有這個參數：測試時會把它當成全域變數，直接設定成每組測試資料的值"' : '';
  const nameCell = nameEditable
    ? `<input type="text" class="param-name-input" value="${escapeHtml(name)}" placeholder="變數名稱" />`
    : `<code${freeVarTitle}>${escapeHtml(name)}</code>`;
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

  // 輸入範圍跟 AI 選單同一種樣式：下拉改成左右轉盤；輸入框只有一條底線，填好離開後底線消失
  // （placeholder 設成空白，CSS 才能用 :placeholder-shown 分辨「還沒填」）
  tr.querySelectorAll('input[type="text"]').forEach((input) => { if (!input.placeholder) input.placeholder = ' '; });
  tr.querySelectorAll('select').forEach((sel) => makeSelectWheel(sel));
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

// 控制台與程式碼連動：滑過「測試對象」讓左邊鎖定的範圍發亮；滑過某個參數列，左邊這個參數出現的地方發亮
function highlightParamInCode(name, on) {
  document.querySelectorAll('#code-highlight-locked .tok-param').forEach((el) => {
    el.classList.toggle('is-hot', on && el.textContent === name);
  });
}
$('param-table').addEventListener('pointerover', (e) => {
  const tr = e.target.closest('tbody tr');
  const name = tr?.querySelector('[data-param]')?.dataset.param;
  highlightParamInCode(name, !!name);
});
$('param-table').addEventListener('pointerleave', () => highlightParamInCode(null, false));

$('btn-suggest-params').onclick = async () => {
  $('suggest-params-error').classList.add('hidden');
  const fail = (msg) => { reqError = msg; renderReqStatus(); };
  reqError = null;
  const active = getActiveLlm();
  if (!active) {
    fail('還沒設定 AI 供應商的金鑰，請先到「設定」頁面設定。');
    return;
  }
  const requirements = $('domain-context').value.trim();
  if (!requirements) {
    fail('需求還是空的。');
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
  btn.disabled = true;
  setReqStatus('解析中…', { mood: 'busy' });
  reqBusy = true;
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
    reqBusy = false;
    renderParsedRequirements();
  } catch (err) {
    reqBusy = false;
    fail(err.message);
  } finally {
    reqBusy = false;
    renderReqStatus(); // 按鈕能不能按交給狀態決定，不直接解除停用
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
  const domainContext = currentRequirementText().trim();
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
    await refreshRequirementVersionsPicker(currentEnvId);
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

  if (!(await syncLockWithEditor())) {
    $('generate-error').textContent = '程式碼改過後找不到原本選的函式，請在左邊行號旁重新選擇';
    $('generate-error').style.display = 'block';
    return;
  }
  if (!paramBoundsAreComplete()) return; // 程式碼改過可能多了新參數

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

// 變異體狀態：處理中＝旋轉的雙箭頭；其他＝跟測試報告一樣的印章
const LOOP_B_STAMP_LABELS = { killed: '已殺死', not_killed: '未殺死 :(', skipped: '略過', pending: '等待中' };
function loopBStatusMark(status, fallback) {
  if (status === 'running') {
    return '<span class="loopb-running" title="處理中" aria-label="處理中"><svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 12a9 9 0 0 1-15.4 6.4L3 16"/><path d="M3 21v-5h5"/><path d="M3 12a9 9 0 0 1 15.4-6.4L21 8"/><path d="M21 3v5h-5"/></svg></span>';
  }
  const cls = status === 'killed' ? 'killed' : status === 'not_killed' ? 'survived' : 'muted';
  return `<span class="mutation-stamp loopb-stamp ${cls}">${escapeHtml(LOOP_B_STAMP_LABELS[status] || fallback)}</span>`;
}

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
  1: '鎖定目標',
  2: '生成候選',
  3: '驗證',
};

// 翻轉方向標籤：True 綠、False 紅，箭頭灰；short 用在窄欄（T → F）
function flipLabelHtml(direction, short = false) {
  const t = `<span class="tf-true">${short ? 'T' : 'True'}</span>`;
  const f = `<span class="tf-false">${short ? 'F' : 'False'}</span>`;
  const arrow = '<span class="tf-arrow">→</span>';
  return direction === 'T2F' ? t + arrow + f : f + arrow + t;
}

// 測試案例表格（變異回饋的候選案例、測試報告的證據、中斷時的最後一筆）共用同一段：
// 變數名＋值，布林 True 青／False 紅；有 original 時，值跟原案例不同的地方在後面以括號標出原值
function renderTestCaseTableRows(caseObj, { original = null, reinforced = false } = {}) {
  const clean = Object.entries(caseObj || {}).filter(([k]) => !k.startsWith('_'));
  const fmt = (v) => (typeof v === 'boolean' ? (v ? 'True' : 'False') : String(v));
  const cls = (v) => (typeof v === 'boolean' ? `vc-${v}` : reinforced && typeof v === 'number' ? 'vc-num-reinforced' : '');
  return clean.map(([k, v]) => {
    let originalSpan = '';
    if (original && Object.prototype.hasOwnProperty.call(original, k) && fmt(original[k]) !== fmt(v)) {
      originalSpan = ` <span class="vc-original ${typeof original[k] === 'boolean' ? `vc-${original[k]}` : ''}">(${escapeHtml(fmt(original[k]))})</span>`;
    }
    return `<tr><td class="vc-var">${escapeHtml(k)}</td><td class="${cls(v)}">${escapeHtml(fmt(v))}${originalSpan}</td></tr>`;
  }).join('');
}

// 變異運算子的內部名稱（例如 numeric_boundary_witness）對使用者沒意義，改成顯示實際改了什麼：
// 「age >= 65 → age > 65」；推不出來時用中文類別，內部名稱只放在滑鼠提示
const MUTATION_OPERATOR_LABELS = {
  numeric_boundary_witness: '比較邊界改動',
  optional_identity_witness: 'None 判斷反轉',
  string_prefix_witness: '字首判斷反轉',
};
function describeMutation(m) {
  const state = vizReplay.state || {};
  const expr = (state.instrumentedProbes || []).find((p) => p.condition_id === m.condition_id)?.expression
    || Object.values(state.obligations || {}).find((o) => o.condition_id === m.condition_id)?.expression || '';
  let changed = '';
  if (expr && m.operator === 'numeric_boundary_witness') {
    const swap = { '>=': '>', '>': '>=', '<=': '<', '<': '<=', '==': '!=', '!=': '==' };
    const hit = expr.match(/>=|<=|==|!=|>|</);
    if (hit) changed = expr.slice(0, hit.index) + swap[hit[0]] + expr.slice(hit.index + hit[0].length);
  } else if (expr && m.operator === 'optional_identity_witness') {
    changed = /is not None/.test(expr) ? expr.replace('is not None', 'is None') : expr.replace('is None', 'is not None');
  } else if (expr && m.operator === 'string_prefix_witness') {
    changed = `not ${expr}`;
  }
  const text = changed && changed !== expr ? `${expr} → ${changed}` : (MUTATION_OPERATOR_LABELS[m.operator] || m.operator || '');
  return { text, title: m.operator || '' };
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
  const activeChange = active ? describeMutation(active) : null;
  $('loopb-current-main').textContent = active
    ? `${active.mutant_id}${activeChange.text ? ` · ${activeChange.text}` : ''}${active.condition_id ? ` · 目標條件 ${active.condition_id}` : ''}`
    : '尚未開始';
  $('loopb-current-main').title = activeChange?.title ? `變異運算子：${activeChange.title}` : '';
  // 嘗試次數改顯示在「測試對象」的狀態提示（第 1/3 次嘗試・生成候選），這裡不再重複
  $('loopb-current-sub').textContent = '';
  updateCellHint();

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
      ? (m.lastGapClassification ? `最新結果：${escapeHtml(LOOP_B_GAP_LABELS[m.lastGapClassification] || m.lastGapClassification)}` : '')
      : (reasonLabel ? `原因：${escapeHtml(reasonLabel)}` : '');
    return `<div class="loopb-mutant">
      <div class="loopb-mutant-head">
        <span class="loopb-mutant-title" title="${escapeHtml(m.operator ? `變異運算子：${m.operator}` : id)}">${escapeHtml(id)}${m.operator ? ` · ${escapeHtml(describeMutation(m).text)}` : ''}</span>
        ${loopBStatusMark(m.status, statusLabel)}
      </div>
      ${m.condition_id ? `<div class="loopb-mutant-sub">目標條件：${escapeHtml(m.condition_id)}${m.total ? ` (${m.index}/${m.total})` : ''}</div>` : ''}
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
            <span class="viz-candidate-status" style="${c.accepted_to_suite ? 'color:var(--tf-true)' : ''}">${c.accepted_to_suite ? '✓ 已採用' : escapeHtml(label)}</span>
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

let specOracleSeq = 0;
async function attachSpecOracle(summary, raw, requirementsList = parsedRequirements) {
  const usable = (requirementsList || []).some((r) => r.category === 'behavior' &&
    r.expected !== null && r.expected !== undefined);
  if (!raw || raw.spec_oracle || !usable || !lockedSourceCode || !analyzeResult) return;
  const seq = ++specOracleSeq;
  try {
    const resp = await fetch(appUrl('/api/spec-oracle'), {
      method: 'POST',
      headers: csrfHeaders({ 'Content-Type': 'application/json' }),
      body: JSON.stringify({
        source_code: lockedSourceCode,
        func_name: analyzeResult.functions[selectedFuncIdx].name,
        requirements: requirementsList,
        test_suite: raw.test_suite || [],
        gap_coverage_map: raw.gap_coverage_map || {},
      }),
    });
    const data = await resp.json();
    if (!resp.ok || !data.oracle || seq !== specOracleSeq) return;
    raw.spec_oracle = data.oracle;
    renderRunData(summary, raw, requirementsList);
  } catch (err) {
    // 規格判斷是附加資訊：失敗（例如未登入）時報告照常顯示，只是沒有「需求判定」
  }
}

async function loadResult(jobId) {
  const resp = await fetch(appUrl(`/api/jobs/${jobId}/result`));
  const data = await resp.json();
  if (!resp.ok) {
    showProgressError(data.detail || '取得結果失敗');
    return;
  }
  renderRunData(data.summary, data.raw);
  attachSpecOracle(data.summary, data.raw);
  vizReplay.latestRaw = data.raw;
  const hadRealtimeEvents = vizReplay.mode === 'live' &&
    vizReplay.events.some((event) => event.type === 'obligations_created');
  if (hadRealtimeEvents) {
    // 即時事件只有行號；結果到了以後補上逐條件紀錄，之後拖動重播兔子就照實際條件走
    attachProbeRecords(vizReplay.events, data.raw);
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
  // 規格判斷（後端 spec_oracle.py）：佐證這個條件被覆蓋的案例只要有一個跟需求預期不符，
  // 這個條件就不算「符合需求的覆蓋」——跟 storage._requirement_trace_pct 同一套規則
  const oracleGaps = raw.spec_oracle?.gaps || {};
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
    const violates = conditionGaps.some((gap) => oracleGaps[gap.key]?.verdict === 'fail');
    if (structurallyCovered && requirements.length && !violates) traceCovered += 1;
    conditionGaps.forEach((gap) => { traceByGap[gap.key] = requirements; });
  });
  const total = Object.keys(byCondition).length;
  return {
    traceByGap, total, traceCovered, oracleGaps,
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
  const oracle = raw.spec_oracle || null;
  const specFails = oracle ? oracle.summary.fail : 0;
  const headlineEl = $('result-headline');
  const traceComplete = requirementTrace.total === 0 || requirementTrace.traceCovered === requirementTrace.total;
  const rawComplete = summary.coverage_pct >= 100;
  headlineEl.textContent = specFails
    ? `有 ${specFails} 組測試資料的輸出不符合需求，程式可能有錯（見下方標紅的列）`
    : summary.converged && (!rawComplete || !traceComplete)
      ? `可行 obligations 已完成；Raw MC/DC ${summary.coverage_pct}%，需求追溯 ${requirementTrace.percentage}%`
      : summary.headline;
  headlineEl.className = 'headline ' +
    (summary.converged && rawComplete && traceComplete && !specFails ? 'ok' : 'warn');
  const judged = oracle ? oracle.summary.pass + oracle.summary.fail : 0;
  $('stat-spec').textContent = judged ? `${oracle.summary.pass}/${judged}` : '—';
  $('stat-spec').closest('.stat').classList.toggle('is-bad', specFails > 0);
  $('stat-spec').closest('.stat').title = oracle
    ? `符合 ${oracle.summary.pass}、不符 ${oracle.summary.fail}、需求互相矛盾 ${oracle.summary.conflict}、需求未規範 ${oracle.summary.unspecified}`
    : '需求沒有可用的條件式與預期結果，無法判斷輸出是否符合需求';
  $('stat-coverage').textContent = summary.coverage_pct + '%';
  $('stat-feasible-coverage').textContent =
    (summary.feasible_coverage_pct ?? summary.coverage_pct) + '%';
  $('stat-trace-coverage').textContent = requirementTrace.total ? requirementTrace.percentage + '%' : '—';
  $('stat-cases').textContent = summary.test_case_count;
  $('stat-iters').textContent = summary.iteration_count;

  renderCasesTable(raw.test_suite || [], oracle?.cases || null);
  $('advanced-json').textContent = JSON.stringify(raw, null, 2);
  $('report-json').textContent = $('advanced-json').textContent;
  updateExportJsonButton();

  renderTestReport(raw, requirementTrace);
}

const GAP_STATUS_ICONS = {
  covered: '✓', infeasible: '—', gate_exhausted: '✕', uncovered: '○',
};

function renderGapCellButton(gap, reinforcement, failed, specFail = false) {
  if (!gap) return '<span class="report-hint" style="margin:0;">—</span>';
  const statusLabel = GAP_STATUS_LABELS[gap.status] || gap.status;
  const icon = GAP_STATUS_ICONS[gap.status] || '!';
  const marker = reinforcement
    ? '<span class="gap-reinforced-star" title="Loop B 已針對此條件補強測試案例">★</span>'
    : failed
      ? '<span class="gap-mutation-failed-triangle" title="變異體未被殺死，Loop B 補強也未成功">▲</span>'
      : '';
  const specMarker = specFail
    ? '<span class="gap-spec-fail" title="佐證案例的輸出不符合需求，這個條件不計入需求追溯">✕需求</span>'
    : '';
  return (
    `<button type="button" class="gap-cell-btn ${gap.status}" aria-pressed="false" ` +
    `title="${escapeHtml(statusLabel)}" aria-label="${escapeHtml(statusLabel)}" ` +
    `data-gap-direction="${gap.flip_direction}">${icon}${marker}${specMarker}</button>`
  );
}

function renderGapDetailBody(gap, bodyEl, requirementTrace, reinforcement, failed) {
  bodyEl.innerHTML = '';
  const specVerdict = requirementTrace.oracleGaps?.[gap.key];
  if (specVerdict && specVerdict.verdict === 'fail') {
    const box = document.createElement('div');
    box.className = 'spec-fail-box';
    box.textContent = `不符合需求：${specVerdictText(specVerdict)}。這個條件不計入需求追溯。`;
    bodyEl.appendChild(box);
  }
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
    const rowsHtml = primary
      ? `<table class="viz-candidate-table"><tbody>${renderTestCaseTableRows(primary, { original: reinforcement ? original : null, reinforced: !!reinforcement })}</tbody></table>`
      : '<div class="gap-testcase">此缺口沒有可顯示的測試案例</div>';
    const stamps = [
      reinforcement && '<span class="mutation-stamp killed">已殺死</span>',
      failed && '<span class="mutation-stamp survived">未殺死 :(</span>',
    ].filter(Boolean).join('');
    const tc = document.createElement('div');
    tc.className = 'viz-candidate';
    tc.innerHTML =
      `<div class="viz-candidate-head"><span>測試案例</span><span class="viz-candidate-head-right">${stamps}</span></div>${rowsHtml}`;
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

$('report-data-picker').onchange = ({target}) => {
  $('report-data-title').textContent = target.selectedOptions[0].textContent;
  $('report-iterations').hidden = target.value !== 'iterations';
  $('report-json').hidden = target.value !== 'json';
  $('report-cases').hidden = target.value !== 'cases';
  updateExportJsonButton();
};

// 匯出 JSON：只在「原始回傳 JSON」頁、而且有內容時出現，存成 mynsn-report-<執行紀錄>-<日期>.json
function updateExportJsonButton() {
  $('btn-export-json').hidden = $('report-data-picker').value !== 'json' || !$('report-json').textContent.trim();
}
$('btn-export-json').onclick = () => {
  const text = $('report-json').textContent;
  if (!text.trim()) return;
  const stamp = new Date().toISOString().slice(0, 10);
  const runPart = currentRunId ? `-${String(currentRunId).slice(0, 8)}` : '';
  const url = URL.createObjectURL(new Blob([text], { type: 'application/json' }));
  const a = document.createElement('a');
  a.href = url;
  a.download = `mynsn-report${runPart}-${stamp}.json`;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
};

function clearReportData() {
  $('report-iterations').replaceChildren();
  $('report-json').textContent = '';
  updateExportJsonButton();
  $('cases-table').tHead.replaceChildren();
  $('cases-table').tBodies[0].replaceChildren();
  $('report-cases-meta').replaceChildren();
  $('report-cases-meta').title = '';
}

// 重播按鈕旁的摘要：這次執行的 Raw MC/DC · 可行 MC/DC · 需求追溯，
// 加上總消耗 token（Loop A＋變異測試）與生成時間（建立到完成）；數字主題紅
function renderCasesMeta(run, raw) {
  const listed = currentEnvRuns.find((r) => r.id === (run?.id || currentRunId)) || run || {};
  const coverage = COVERAGE_TREND_SERIES.filter((s) => listed[s.key] != null)
    .map((s) => `${escapeHtml(s.label)} <b>${escapeHtml(String(listed[s.key]))}%</b>`);
  const loopA = Number(raw?.total_tokens) || 0;
  const loopB = (raw?.loop_b_evidence?.prompt_records || []).reduce((sum, r) => {
    const u = r?.token_usage || {};
    return sum + (Number(u.prompt_tokens) || 0) + (Number(u.completion_tokens) || 0);
  }, 0);
  const total = loopA + loopB;
  const parts = [...coverage];
  if (total) {
    parts.push(`總消耗 <b>${total.toLocaleString()}</b> tokens`
      + (loopB ? `（生成 ${loopA.toLocaleString()}＋變異測試 ${loopB.toLocaleString()}）` : ''));
  }
  const start = run?.created_at ? Date.parse(run.created_at) : NaN;
  const end = run?.finished_at ? Date.parse(run.finished_at) : NaN;
  if (Number.isFinite(start) && Number.isFinite(end) && end >= start) {
    const sec = Math.round((end - start) / 1000);
    const m = Math.floor(sec / 60);
    parts.push(`生成時間 <b>${m ? `${m} 分 ` : ''}${sec % 60} 秒</b>`);
  }
  const meta = $('report-cases-meta');
  meta.innerHTML = parts.join(' · ');
  meta.title = meta.textContent;
}

function renderTestReport(raw, requirementTrace) {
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
    `<thead><tr><th>條件</th><th>${flipLabelHtml('T2F')}</th><th>${flipLabelHtml('F2T')}</th></tr></thead><tbody></tbody>`;
  const tbody = table.querySelector('tbody');

  const evidence = document.createElement('section');
  evidence.className = 'report-evidence';
  let firstUncovered;
  byCondition.forEach((group) => {
    const row = document.createElement('tr');
    row.className = 'gap-row';
    row.innerHTML =
      `<td class="gap-row-expr">${escapeHtml(group.expr)}</td>` +
      `<td>${renderGapCellButton(group.dirs.T2F, group.reinforcement, group.failed, requirementTrace.oracleGaps?.[group.dirs.T2F?.key]?.verdict === 'fail')}</td>` +
      `<td>${renderGapCellButton(group.dirs.F2T, group.reinforcement, group.failed, requirementTrace.oracleGaps?.[group.dirs.F2T?.key]?.verdict === 'fail')}</td>`;
    tbody.appendChild(row);

    row.querySelectorAll('.gap-cell-btn').forEach(btn => {
      const gap = group.dirs[btn.dataset.gapDirection];
      if (!['covered', 'infeasible'].includes(gap.status)) {
        row.dataset.uncovered = 'true';
        firstUncovered ??= btn;
      }
      btn.onclick = () => {
        table.querySelector('[aria-pressed="true"]')?.setAttribute('aria-pressed','false');
        btn.setAttribute('aria-pressed','true');
        const heading = document.createElement('strong');
        heading.innerHTML = escapeHtml(group.expr) + ' · ' + flipLabelHtml(gap.flip_direction);
        const body = document.createElement('div');
        evidence.replaceChildren(heading, body);
        renderGapDetailBody(gap, body, requirementTrace, group.reinforcement, group.failed);
        evidence.scrollTop = 0;
      };
    });
  });
  const columns = document.createElement('div');
  columns.className = 'report-columns';
  const list = document.createElement('section');
  const filter = document.createElement('select');
  filter.setAttribute('aria-label','條件篩選');
  filter.add(new Option('全部','all'));
  filter.add(new Option('未覆蓋','uncovered'));
  filter.value = firstUncovered ? 'uncovered' : 'all';
  filter.onchange = () => {
    filter.title = '條件篩選：' + filter.selectedOptions[0].textContent;
    for (const row of tbody.rows) row.hidden = filter.value === 'uncovered' && !row.dataset.uncovered;
    const first = filter.value === 'uncovered' ? firstUncovered : table.querySelector('.gap-cell-btn');
    if (first) first.click();
    else evidence.innerHTML = '<div class="report-empty-state"><svg viewBox="0 0 32 32" width="32" height="32" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" aria-hidden="true"><circle cx="13" cy="13" r="8"/><path d="m19 19 7 7M10 13h6"/></svg><span>沒有符合條件的紀錄。</span></div>';
  };
  const control = document.createElement('span');
  control.className = 'title-picker gap-filter-picker';
  control.innerHTML = '<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round" aria-hidden="true"><path d="M3 5h18l-7 8v5l-4 2v-7Z"/></svg>';
  control.appendChild(filter);
  table.tHead.rows[0].cells[0].appendChild(control);
  list.appendChild(table);
  columns.append(list,evidence);
  container.appendChild(columns);
  filter.onchange();

  const iterations = $('report-iterations');
  iterations.replaceChildren();

  const conditionIds = [...new Set(gaps.map((g) => g.condition_id).filter(Boolean))];
  const exprByCondition = {};
  gaps.forEach((g) => { exprByCondition[g.condition_id] = g.condition_expr; });
  const maxCount = Math.max(1, ...conditionIds.map((cid) => iterCountByCondition[cid] || 0));

  if (!conditionIds.length) {
    const empty = document.createElement('div');
    empty.className = 'report-hint';
    empty.style.margin = '0';
    empty.textContent = '此次沒有可列出的條件。';
    iterations.appendChild(empty);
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
      iterations.appendChild(row);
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
  attachSpecOracle(summary, raw);
  vizReplay.latestRaw = raw;
  loadVizEvents(synthesizeVizEvents(raw), 'evidence', true);
  switchCodeTab('locked');
  goToStep(4);
}

const SPEC_VERDICT_LABELS = {
  pass: '符合', fail: '不符', conflict: '需求矛盾', unspecified: '未規範',
};
function specVerdictText(v) {
  if (!v) return '';
  const ids = (v.requirement_ids || []).join('、');
  const actual = v.actual_error ? `例外（${v.actual_error}）` : fmtSpecValue(v.actual);
  if (v.verdict === 'fail') return `${ids} 預期 ${fmtSpecValue(v.expected)}，實際 ${actual}`;
  if (v.verdict === 'conflict') return `${ids} 對這組輸入的預期互相矛盾（${fmtSpecValue(v.expected)}）`;
  if (v.verdict === 'unspecified') return `沒有需求涵蓋這組輸入；實際 ${actual}`;
  return `${ids} 預期 ${fmtSpecValue(v.expected)}，實際 ${actual}`;
}

function renderCasesTable(cases, oracleCases = null) {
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
  if (oracleCases) {
    const th = document.createElement('th');
    th.textContent = '需求判定';
    trHead.appendChild(th);
  }
  thead.appendChild(trHead);

  cases.forEach((c, i) => {
    const tr = document.createElement('tr');
    const verdict = oracleCases ? oracleCases[i] : null;
    if (verdict?.verdict === 'fail') tr.classList.add('spec-fail-row');
    keys.forEach((k) => {
      const td = document.createElement('td');
      const v = c[k];
      if (typeof v === 'boolean') {
        td.innerHTML = v ? '<span class="tf-true">True</span>' : '<span class="tf-false">False</span>'; // 布林值：True 青、False 紅，不用徽章
      } else {
        td.textContent = v;
      }
      tr.appendChild(td);
    });
    if (oracleCases) {
      const td = document.createElement('td');
      if (verdict) {
        td.innerHTML = `<span class="spec-verdict ${verdict.verdict}">${SPEC_VERDICT_LABELS[verdict.verdict]}</span>`;
        td.title = specVerdictText(verdict);
      } else {
        td.textContent = '—';
      }
      tr.appendChild(td);
    }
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
  paramStateByFunction = {};
  if (currentStep === 4 || currentStep === 4.5) {
    alert('測試生成進行中，請等它完成或取消後再新增程式碼');
    return;
  }
  resetWorkspaceState();
  // 需求與參數也清空，避免沿用上一個環境的設定
  resetRequirementPicker();
  $('domain-context').value = '';
  parsedRequirements = [];
  requirementAmbiguities = [];
  renderParsedRequirements();
  $('param-table').querySelector('tbody').innerHTML = '';
  renderVersionsTimeline([]);
  $('versions-diff-area').innerHTML = '';
  $('report-run-picker').replaceChildren(new Option('尚無測試紀錄', ''));
  $('coverage-trend-chart').innerHTML = '';
  clearReportData();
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
      <span class="code-slide-card-meta">${env.func_name ? '' : '未選函式 · '}${escapeHtml(fmtTime(env.updated_at))}</span>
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
    renderVersionsTimeline([]);
    $('versions-diff-area').innerHTML = '';
    $('report-run-picker').replaceChildren(new Option('尚無測試紀錄', ''));
    $('coverage-trend-chart').innerHTML = '';
    clearReportData();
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
  dropRequirementPreview();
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

// 載入中畫面：蓋住導覽列以下的所有內容，中間一隻走路的兔子＋Loading 後面的點 . → .. → ... 輪流
var pageLoadingTimer = null;
function showPageLoading(on) {
  const el = $('page-loading');
  const dots = $('page-loading-dots');
  clearInterval(pageLoadingTimer);
  if (on) {
    el.hidden = false;
    requestAnimationFrame(() => el.classList.add('is-on'));
    setBunAnim(el.querySelector('.page-loading-bun'), 'walk');
    let n = 0;
    dots.textContent = '.';
    pageLoadingTimer = setInterval(() => { n = (n + 1) % 3; dots.textContent = '.'.repeat(n + 1); }, 400);
    return;
  }
  el.classList.remove('is-on');
  setTimeout(() => { if (!el.classList.contains('is-on')) el.hidden = true; }, 250);
}

async function openEnvironment(envId) {
  paramStateByFunction = {};
  switchPage('test');
  showPageLoading(true);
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
    dropRequirementPreview();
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
    setTestScreenFocus('report'); // 切換環境後先看測試報告
    notebookQuiet = false;
    resetNotebookBaseline();
  } catch (err) {
    notebookQuiet = false;
    showPageLoading(false);
    if (landingViewState === 'test-entering') resetLandingHomeState();
    alert(err.message);
  } finally {
    showPageLoading(false);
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
    renderVersionsTimeline([], err.message);
  }
}

function renderVersionsTimeline(versions, emptyLabel = '尚無程式版本') {
  const picker = $('versions-timeline');
  versionDiffSeq++;
  selectedVersionIdx = null;
  picker.replaceChildren();
  picker.disabled = !versions.length;
  if (!versions.length) {
    picker.add(new Option(emptyLabel, ''));
    updateNotebookTitle();
    $('versions-diff-area').replaceChildren();
    return;
  }
  for (let idx = versions.length - 1; idx >= 0; idx--) {
    const version = versions[idx];
    const latest = idx === versions.length - 1 ? '（最新）' : '';
    const label = versionLetter(idx);
    const option = new Option(label + ' · ' + fmtTime(version.created_at) + latest, idx);
    option.dataset.versionLabel = label;
    picker.add(option);
  }
  showVersionDiff(versions.length - 1);
}
$('versions-timeline').onchange = (event) => showVersionDiff(Number(event.target.value));

// 版本比較對象：'prev'＝所選版本相對於前一版的變更；'current'＝所選版本 → 編輯區目前的程式碼（含未儲存修改）
var versionCompareMode = 'prev'; // var：版本按鈕可能在載入初期就被更新
var selectedVersionIdx = null;
let versionDiffSeq = 0;

async function showVersionDiff(idx) {
  updateNotebookTitle();
  selectedVersionIdx = idx;
  updateVersionRevertButton();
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
  const live = run?.status === 'running' || run?.status === 'queued';
  btn.classList.toggle('is-live', live);
  btn.title = live ? '查看生成過程' : '重播生成過程';
  btn.setAttribute('aria-label', btn.title);
  if (!run) {
    btn.disabled = true;
    actionBtn.disabled = true;
    actionBtn.innerHTML = trashIconSvg();
    return;
  }
  if (live) {
    btn.disabled = !run.ifl_job_id;
    actionBtn.title = '停止測試';
    actionBtn.setAttribute('aria-label', '停止測試');
    actionBtn.innerHTML = stopIconSvg();
  } else {
    btn.disabled = !raw;
    actionBtn.title = '刪除測試';
    actionBtn.setAttribute('aria-label', '刪除測試');
    actionBtn.innerHTML = trashIconSvg();
  }
  actionBtn.disabled = false;
}

function stopIconSvg() {
  return '<svg viewBox="0 0 24 24" aria-hidden="true" fill="currentColor"><rect x="6" y="5" width="4" height="14" rx="1"></rect><rect x="14" y="5" width="4" height="14" rx="1"></rect></svg>';
}

function trashIconSvg() {
  return '<svg viewBox="0 0 24 24" aria-hidden="true"><path fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" d="M3 6h18M9 6V3h6v3M6 6l1 15h10l1-15M10 10v7m4-7v7"/></svg>';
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
    clearReportData();
    $('report-content').innerHTML = '<div class="report-hint">這個環境還沒有任何執行紀錄。</div>';
  }
}

function renderReportRunPicker(runs) {
  const sel = $('report-run-picker');
  sel.innerHTML = '';
  if (!runs.length) sel.add(new Option('尚無測試紀錄', ''));
  runs.forEach((r) => {
    const opt = document.createElement('option');
    opt.value = r.id;
    const cov = r.coverage_pct != null ? `${r.coverage_pct}%` : '—';
    const codeLabel = versionLetter(currentEnvVersions.findIndex(v => v.id === r.version_id));
    const reqOption = Array.from($('requirements-version-picker').options).find(o => o.value === r.requirement_version_id);
    const versionLabel = `程式版本 ${codeLabel || r.version_hash?.slice(0, 8) || '未記錄'} · 需求版本 ${reqOption?.dataset.versionLabel || r.requirement_version_id || '未記錄'}`;
    opt.textContent = `${fmtTime(r.created_at)} · ${versionLabel}`;
    opt.title = `${runStatusLabel(r.status)} · ${cov}`;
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
    const rows = renderTestCaseTableRows(progress.latest_case);
    parts.push(
      '<div class="viz-candidate"><div class="viz-candidate-head"><span>最後一筆測試案例</span></div>' +
      `<table class="viz-candidate-table"><tbody>${rows}</tbody></table></div>`
    );
  }
  return parts.join('');
}

async function loadRunIntoReport(runId) {
  currentRunId = runId;
  clearReportData();
  $('report-content').textContent = '載入報告中…';
  $('report-run-picker').value = runId;
  renderCoverageTrendChart(currentEnvRuns);
  try {
    const resp = await fetch(appUrl(`/api/runs/${runId}`));
    const data = await resp.json();
    if (currentRunId !== runId) return;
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
    if (currentRunId !== runId) return;
    renderRunData(data.summary, data.raw, requirementsForRun);
    renderCasesMeta(data.run, data.raw);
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

  // 只跑過一次也畫：單一個點放在中間（xFor 已處理），沒有線
  if (!points.length) {
    container.innerHTML = '<div class="report-hint" style="margin:0 0 .75rem;">還沒有含覆蓋率的執行紀錄。</div>';
    return;
  }

  const rootRem = parseFloat(getComputedStyle(document.documentElement).fontSize);
  const chartScale = rootRem / 16;
  const W = Math.max(20 * rootRem, container.clientWidth || 35 * rootRem);
  const H = Math.max(84 * chartScale, Math.min(126 * chartScale, window.innerHeight * .18));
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

  container.parentElement.querySelector('.trend-legend').innerHTML = COVERAGE_TREND_SERIES
    .map(s => `<span style="--series-color:${s.color}">${s.label}</span>`).join('');

  container.innerHTML = `
    <svg viewBox="0 0 ${W} ${H}" width="100%" height="${H}">
      ${gridLines}
      ${seriesSvg}
      ${hitZones}
    </svg>
  `;

  const selected = points.find(p => p.id === currentRunId) || points[points.length - 1];
  const pointSummary = p => [fmtTime(p.created_at), ...COVERAGE_TREND_SERIES
    .filter(s => p[s.key] != null).map(s => s.label + ' ' + p[s.key] + '%')].join(' · ');
  $('trend-tooltip').textContent = pointSummary(selected);
  container.querySelectorAll('.trend-dot-hit').forEach((el) => {
    el.addEventListener('click', () => loadRunIntoReport(el.dataset.runId));
    el.addEventListener('mouseenter', () => {
      const p = points[Number(el.dataset.idx)];
      $('trend-tooltip').textContent = pointSummary(p);
    });
    el.addEventListener('mouseleave', () => { $('trend-tooltip').textContent = pointSummary(selected); });
  });
}

new ResizeObserver(() => {
  if (currentEnvRuns.length) renderCoverageTrendChart(currentEnvRuns);
}).observe($('coverage-trend-chart'));
