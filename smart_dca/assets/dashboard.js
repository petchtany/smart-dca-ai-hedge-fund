const renderedCharts = new Map();

function toggleAddDrawer() {
  const d = document.getElementById('addDrawer');
  if (!d) return;
  d.classList.toggle('open');
  if (d.classList.contains('open')) {
    const inp = document.getElementById('newTickerInput');
    if (inp) inp.focus();
  }
}

// --- Screener Search & Quick Filter ---
let activeScreenerFilter = 'all';
function setScreenerFilter(mode, btn) {
  activeScreenerFilter = mode;
  document.querySelectorAll('.filter-pills .f-pill').forEach(b => b.classList.remove('active'));
  if (btn) btn.classList.add('active');
  filterScreenerTable();
}

function filterScreenerTable() {
  const q = (document.getElementById('screenerSearch')?.value || '').trim().toLowerCase();
  document.querySelectorAll('#screenerTable tbody tr.screener-row').forEach(row => {
    const t = (row.dataset.ticker || '').toLowerCase();
    const n = (row.dataset.name || '').toLowerCase();
    const matchText = !q || t.includes(q) || n.includes(q);
    let matchFilter = true;
    if (activeScreenerFilter === 'hit') matchFilter = row.dataset.hit === '1';
    else if (activeScreenerFilter === 'quality') matchFilter = row.dataset.quality === '1';
    else if (activeScreenerFilter === 'score') matchFilter = row.dataset.score === '1';
    else if (activeScreenerFilter === 'peg') matchFilter = row.dataset.peg === '1';
    row.style.display = (matchText && matchFilter) ? '' : 'none';
  });
}

function renderChart(cfg) {
  const container = document.getElementById(cfg.id);
  if (!container || container.clientWidth === 0) return;
  if (renderedCharts.has(cfg.id)) {
    const existing = renderedCharts.get(cfg.id);
    existing.applyOptions({ width: container.clientWidth });
    existing.timeScale().fitContent();
    return;
  }

  const chart = LightweightCharts.createChart(container, {
    width: container.clientWidth,
    layout: { background: { type: 'solid', color: '#090d16' }, textColor: '#94a3b8' },
    grid: { vertLines: { color: '#172033' }, horzLines: { color: '#172033' } },
    crosshair: { mode: LightweightCharts.CrosshairMode.Normal },
    rightPriceScale: { borderColor: '#26334d' },
    timeScale: { borderColor: '#26334d', timeVisible: true },
  });
  renderedCharts.set(cfg.id, chart);

  const candleSeries = chart.addCandlestickSeries({
    upColor: '#22c55e', downColor: '#ef4444', borderVisible: false, wickUpColor: '#22c55e', wickDownColor: '#ef4444',
  });
  candleSeries.setData(cfg.candles);
  if (cfg.markers && cfg.markers.length > 0) candleSeries.setMarkers(cfg.markers);

  chart.addLineSeries({ color: '#f59e0b', lineWidth: 2, title: 'EMA 50' }).setData(cfg.ema50);
  chart.addLineSeries({ color: '#a855f7', lineWidth: 2, title: 'EMA 200' }).setData(cfg.ema200);

  candleSeries.createPriceLine({ price: cfg.tier1, color: '#4ade80', lineWidth: 2, lineStyle: LightweightCharts.LineStyle.Dashed, axisLabelVisible: true, title: 'ไม้ 1 (30%)' });
  candleSeries.createPriceLine({ price: cfg.tier2, color: '#22c55e', lineWidth: 2, lineStyle: LightweightCharts.LineStyle.Solid, axisLabelVisible: true, title: 'ไม้ 2 (40%)' });
  candleSeries.createPriceLine({ price: cfg.tier3, color: '#eab308', lineWidth: 2, lineStyle: LightweightCharts.LineStyle.Dashed, axisLabelVisible: true, title: 'ไม้ 3 (30%)' });

  chart.timeScale().fitContent();
  window.addEventListener('resize', () => {
    if (container.clientWidth > 0) chart.applyOptions({ width: container.clientWidth });
  });
}

function renderVisibleCharts() {
  CHART_CONFIGS.forEach(cfg => {
    const el = document.getElementById(cfg.id);
    if (el && el.offsetParent !== null) renderChart(cfg);
  });
}

let backtestLoaded = false;
let deepDiveInitialized = false;
function switchMainTab(tabName) {
  document.querySelectorAll('.tab-pane').forEach(p => p.classList.remove('active'));
  document.querySelectorAll('.nav-tab-btn').forEach(b => b.classList.remove('active'));
  const targetPane = document.getElementById('tab-' + tabName);
  const targetBtn = document.getElementById('tabBtn-' + tabName);
  if (targetPane) targetPane.classList.add('active');
  if (targetBtn) targetBtn.classList.add('active');
  window.scrollTo({ top: 0, behavior: 'smooth' });
  if (tabName === 'deepdive') {
    if (!deepDiveInitialized && CHART_CONFIGS.length > 0) {
      openStockDeepDive(CHART_CONFIGS[0].ticker);
      return;
    }
    setTimeout(renderVisibleCharts, 60);
  }
  if (tabName === 'backtest' && !backtestLoaded) runBacktestFromApi();
}

function openStockDeepDive(ticker) {
  deepDiveInitialized = true;
  switchMainTab('deepdive');
  document.querySelectorAll('.stock-pick-btn').forEach(b => b.classList.toggle('active', b.getAttribute('data-pick') === ticker));
  const showAllBtn = document.getElementById('showAllStocksBtn');
  if (showAllBtn) showAllBtn.classList.remove('active');
  document.querySelectorAll('.stock-card').forEach(card => {
    card.style.display = (card.getAttribute('data-ticker') === ticker) ? '' : 'none';
  });
  setTimeout(renderVisibleCharts, 60);
}

function filterCards(mode, btn) {
  deepDiveInitialized = true;
  document.querySelectorAll('.stock-pick-btn').forEach(b => b.classList.remove('active'));
  if (btn) btn.classList.add('active');
  document.querySelectorAll('.stock-card').forEach(card => {
    if (mode === 'all') card.style.display = '';
    else if (mode === 'score') card.style.display = card.dataset.score === '1' ? '' : 'none';
    else if (mode === 'hit') card.style.display = card.dataset.hit === '1' ? '' : 'none';
    else if (mode === 'peg') card.style.display = card.dataset.peg === '1' ? '' : 'none';
  });
  setTimeout(renderVisibleCharts, 60);
}

function toggleCompactMode() {
  document.body.classList.toggle('compact-mode');
  const btn = document.getElementById('toggleCompactBtn');
  if (document.body.classList.contains('compact-mode')) {
    btn.textContent = '📈 แสดงกราฟ';
  } else {
    btn.textContent = '🗂️ ย่อกราฟ';
    setTimeout(renderVisibleCharts, 60);
  }
}

let sortAsc = false;
let lastSortCol = 4;
function sortScreener(colIdx, numeric) {
  if (colIdx === lastSortCol) sortAsc = !sortAsc;
  else {
    lastSortCol = colIdx;
    sortAsc = !numeric; // default A->Z for text, High->Low for numbers
  }
  const tbody = document.querySelector('#screenerTable tbody');
  const rows = Array.from(tbody.querySelectorAll('tr'));
  rows.sort((a, b) => {
    const cellA = a.children[colIdx];
    const cellB = b.children[colIdx];
    if (numeric) {
      const vA = parseFloat(cellA.getAttribute('data-val')) || 0;
      const vB = parseFloat(cellB.getAttribute('data-val')) || 0;
      return sortAsc ? (vA - vB) : (vB - vA);
    }
    return sortAsc ? cellA.innerText.localeCompare(cellB.innerText) : cellB.innerText.localeCompare(cellA.innerText);
  });
  rows.forEach(r => tbody.appendChild(r));

  document.querySelectorAll('#screenerTable thead th').forEach((th, idx) => {
    th.classList.toggle('sorted', idx === colIdx);
    const ind = th.querySelector('.sort-ind');
    if (ind) ind.textContent = (idx === colIdx) ? (sortAsc ? '▲' : '▼') : '⇅';
  });
}

// Keyboard shortcuts: '/' focuses screener search, Escape closes add drawer
document.addEventListener('keydown', (ev) => {
  const tag = (ev.target && ev.target.tagName) ? ev.target.tagName.toLowerCase() : '';
  const isTyping = tag === 'input' || tag === 'textarea' || tag === 'select';
  if (ev.key === '/' && !isTyping) {
    const search = document.getElementById('screenerSearch');
    if (search && search.offsetParent !== null) {
      ev.preventDefault();
      search.focus();
      search.select();
    }
  } else if (ev.key === 'Escape') {
    const drawer = document.getElementById('addDrawer');
    if (drawer && drawer.classList.contains('open')) drawer.classList.remove('open');
  }
});

// --- Interactive Monthly Budget Calculator ---
const STORAGE_KEY = 'smart_dca_prefs_v4';
const selectedTickers = new Set(CHART_CONFIGS.map(c => c.ticker));

function setBudgetPreset(amount, cur) {
  document.getElementById('currencySelect').value = cur;
  document.getElementById('fxGroup').style.display = cur === 'THB' ? 'flex' : 'none';
  document.getElementById('budgetInput').value = amount;
  document.getElementById('budgetInput').step = cur === 'THB' ? '1000' : '50';
  saveAndRecalc();
}

function selectAllTickers(checked) {
  selectedTickers.clear();
  if (checked) CHART_CONFIGS.forEach(c => selectedTickers.add(c.ticker));
  document.querySelectorAll('#tickerToggles input[type="checkbox"]').forEach(cb => {
    cb.checked = checked;
  });
  saveAndRecalc();
}

function loadSavedPrefs() {
  try {
    const raw = localStorage.getItem(STORAGE_KEY);
    if (!raw) return;
    const prefs = JSON.parse(raw);
    if (prefs.currency) {
      document.getElementById('currencySelect').value = prefs.currency;
      document.getElementById('fxGroup').style.display = prefs.currency === 'THB' ? 'flex' : 'none';
    }
    if (prefs.budget) document.getElementById('budgetInput').value = prefs.budget;
    if (prefs.mode) document.getElementById('modeSelect').value = prefs.mode;
    if (Array.isArray(prefs.unchecked)) prefs.unchecked.forEach(t => selectedTickers.delete(t));
  } catch (e) {}
}

function savePrefs() {
  try {
    const unchecked = CHART_CONFIGS.map(c => c.ticker).filter(t => !selectedTickers.has(t));
    localStorage.setItem(STORAGE_KEY, JSON.stringify({
      budget: document.getElementById('budgetInput').value,
      currency: document.getElementById('currencySelect').value,
      mode: document.getElementById('modeSelect').value,
      unchecked: unchecked,
    }));
  } catch (e) {}
}

function saveAndRecalc() { savePrefs(); recalcBudget(); }

function initBudgetCalculator() {
  loadSavedPrefs();
  const wrap = document.getElementById('tickerToggles');
  if (!wrap) return;
  CHART_CONFIGS.forEach(cfg => {
    const lbl = document.createElement('label');
    lbl.className = 'ticker-toggle';
    const cb = document.createElement('input');
    cb.type = 'checkbox';
    cb.checked = selectedTickers.has(cfg.ticker);
    cb.onchange = () => {
      if (cb.checked) selectedTickers.add(cfg.ticker);
      else selectedTickers.delete(cfg.ticker);
      saveAndRecalc();
    };
    lbl.appendChild(cb);
    lbl.appendChild(document.createTextNode(`${cfg.ticker} (${cfg.dip_score})`));
    wrap.appendChild(lbl);
  });
  recalcBudget();
}

function onCurrencyChange() {
  const cur = document.getElementById('currencySelect').value;
  const fxGroup = document.getElementById('fxGroup');
  const budgetInput = document.getElementById('budgetInput');
  const fx = parseFloat(document.getElementById('fxInput').value) || LIVE_FX_USD_THB;
  if (cur === 'THB') {
    fxGroup.style.display = 'flex';
    budgetInput.value = Math.round((parseFloat(budgetInput.value) || 1000) * fx / 500) * 500;
    budgetInput.step = '1000';
  } else {
    fxGroup.style.display = 'none';
    budgetInput.value = Math.round((parseFloat(budgetInput.value) || 35000) / fx / 50) * 50;
    budgetInput.step = '50';
  }
  saveAndRecalc();
}

function fmtMoney(val, cur) {
  const sym = cur === 'THB' ? '฿' : '$';
  return sym + val.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}

let lastOrderPlanLines = [];

function updateTargetWeightSum() {
  const badge = document.getElementById('targetWeightSumBadge');
  if (!badge) return;
  let sum = 0;
  document.querySelectorAll('#holdingsTable input[data-field="target_weight_pct"]').forEach(inp => {
    sum += Math.max(0, parseFloat(inp.value) || 0);
  });
  const rounded = Math.round(sum * 10) / 10;
  badge.classList.remove('ok', 'warn', 'over');
  if (Math.abs(rounded - 100) <= 0.1) {
    badge.classList.add('ok');
    badge.textContent = `รวมเป้าหมาย: ${rounded}% / 100% ✓`;
  } else if (rounded > 100) {
    badge.classList.add('over');
    badge.textContent = `รวมเป้าหมาย: ${rounded}% (เกิน 100% อยู่ +${(rounded - 100).toFixed(1)}%)`;
  } else if (rounded > 0) {
    badge.classList.add('warn');
    badge.textContent = `รวมเป้าหมาย: ${rounded}% / 100% (เหลือ ${(100 - rounded).toFixed(1)}%)`;
  } else {
    badge.textContent = 'รวมเป้าหมาย: 0% / 100%';
  }
}

async function copyOrderPlan() {
  if (!lastOrderPlanLines || lastOrderPlanLines.length === 0) {
    showToast('ยังไม่มีรายการคำสั่งให้คัดลอก');
    setTimeout(hideToast, 2200);
    return;
  }
  const text = lastOrderPlanLines.join('\n');
  try {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(text);
    } else {
      const ta = document.createElement('textarea');
      ta.value = text;
      document.body.appendChild(ta);
      ta.select();
      document.execCommand('copy');
      document.body.removeChild(ta);
    }
    showToast('✅ คัดลอกแผนส่งคำสั่ง (Order Plan) ลงคลิปบอร์ดแล้ว!', true);
    setTimeout(hideToast, 2600);
  } catch (e) {
    showToast('⚠️ ไม่สามารถคัดลอกอัตโนมัติได้');
    setTimeout(hideToast, 2400);
  }
}

function recalcBudget() {
  const budget = Math.max(0, parseFloat(document.getElementById('budgetInput').value) || 0);
  const cur = document.getElementById('currencySelect').value;
  const fx = parseFloat(document.getElementById('fxInput').value) || LIVE_FX_USD_THB;
  const mode = document.getElementById('modeSelect').value;

  let active = CHART_CONFIGS.filter(c => selectedTickers.has(c.ticker));
  if (mode === 'top3_only') active = active.slice().sort((a, b) => b.dip_score - a.dip_score).slice(0, 3);

  let rawWeights = active.map(c => {
    if (mode === 'equal_mult') return c.dca_mult_num;
    const dipFactor = Math.pow(Math.max(c.dip_score - 30, 10) / 50.0, 2.0);
    const qualityFactor = (c.quality_gate === 'VALUE_TRAP') ? 0.25 : ((c.quality_score || 50) >= 72 ? 1.2 : 1.0);
    const trimFactor = c.trim_signal ? 0.45 : 1.0;
    const knifeFactor = (c.stabilization_status === 'FALLING_KNIFE') ? 0.75 : ((c.stabilization_status === 'STABILIZING_BASE') ? 1.15 : 1.0);
    const upsideBonus = c.upside > 25 ? 1.25 : (c.upside > 10 ? 1.0 : 0.8);
    const aiBonus = c.ai_weight > 0 ? 1.35 : 1.0;
    let baseW = dipFactor * qualityFactor * trimFactor * knifeFactor * upsideBonus * aiBonus;

    if (mode === 'rebalance_dip') {
      const target = c.holding_target_weight_pct || 0;
      const actual = c.holding_actual_weight_pct || 0;
      if (target > 0) {
        const deficit = target - actual; // positive = underweight, negative = overweight
        if (deficit > 0) baseW *= (1.0 + Math.min(2.0, deficit / 5.0));
        else if (deficit <= -5) baseW *= 0.25;
        else baseW *= Math.max(0.4, 1.0 + deficit / 10.0);
      } else if (actual >= 25) {
        baseW *= 0.35;
      }
    }
    return baseW;
  });

  const totalWeight = rawWeights.reduce((acc, v) => acc + v, 0) || 1.0;
  const tbody = document.getElementById('calcTableBody');
  tbody.innerHTML = '';

  let totalNow = 0, totalLim12 = 0, totalRes = 0;
  const modeLabel = document.getElementById('modeSelect')?.selectedOptions?.[0]?.textContent || mode;
  lastOrderPlanLines = [
    `Smart DCA Order Plan | งบรวม ${fmtMoney(budget, cur)} (${cur}) | เรต ฿${fx.toFixed(2)}/USD`,
    `สูตร: ${modeLabel}`,
    '------------------------------------------------------------',
  ];

  active.forEach((c, i) => {
    const w = rawWeights[i] / totalWeight;
    const alloc = budget * w;
    // Use Core DCA + Capped Reserve split from backend (already linked to Macro Radar, Earnings Guard, Quality Gate & Trim)
    const sp = c.alloc_splits || { now: 0.70, t1: 0.18, t2: 0.08, t3: 0.04 };
    const pNow = sp.now ?? 0.70;
    const pT1 = sp.t1 ?? 0.18;
    const pT2 = sp.t2 ?? 0.08;
    const pT3 = sp.t3 ?? 0.04;

    const aNow = alloc * pNow, aT1 = alloc * pT1, aT2 = alloc * pT2, aT3 = alloc * pT3;
    totalNow += aNow; totalLim12 += (aT1 + aT2); totalRes += aT3;

    const stockCur = (c.currency || 'USD').toUpperCase();
    const ratePerUsd = (stockCur === 'THB') ? fx : LIVE_FX_RATES[stockCur];
    let estSharesTxt = 'N/A หุ้น';
    if (ratePerUsd && ratePerUsd > 0 && c.close > 0) {
      const allocUsd = (cur === 'THB') ? (alloc / fx) : alloc;
      const allocInStockCur = allocUsd * ratePerUsd;
      estSharesTxt = `≈ ${(allocInStockCur / c.close).toFixed(2)} หุ้น`;
    }
    const sSym = c.currency_symbol || '$';
    const tags = [];
    if (c.quality_gate === 'VALUE_TRAP') tags.push('<span class="badge-danger">⚠️ Trap</span>');
    if (c.trim_signal) tags.push('<span class="badge-warn">🔥 Trim</span>');
    if (c.stabilization_status === 'FALLING_KNIFE') tags.push('<span class="badge-danger">🔪 ระวังมีด</span>');
    if (c.rebalance_action === 'TRIM_OVERWEIGHT') tags.push('<span class="badge-warn">⚖️ เกินเป้า</span>');
    else if (c.rebalance_action === 'UNDERWEIGHT_BUY') tags.push('<span class="badge-quality">⚖️ ต่ำกว่าเป้า</span>');
    if (c.earnings_guard_active) tags.push(`<span class="badge-warn">🛡️ งบ ${c.days_to_earnings} วัน</span>`);
    const tagHtml = tags.length ? `<br>${tags.join(' ')}` : '';

    const tr = document.createElement('tr');
    tr.innerHTML = `
      <td><a href="javascript:void(0)" onclick="openStockDeepDive('${c.ticker}')" style="color:#38bdf8;font-weight:700;text-decoration:none;">${c.ticker}</a> <small class="muted">(${sSym}${c.close.toFixed(2)})</small>${tagHtml}</td>
      <td><span class="green"><strong>${c.dip_score}</strong></span> <small class="muted">· Q${c.quality_score ?? 50} (${c.dca_mult_num.toFixed(1)}x)</small></td>
      <td><strong>${(w * 100).toFixed(1)}%</strong></td>
      <td class="amber"><strong>${fmtMoney(alloc, cur)}</strong><br><small class="muted">${estSharesTxt}</small></td>
      <td class="green"><strong>${fmtMoney(aNow, cur)}</strong><br><small class="muted">${Math.round(pNow*100)}% @ ${sSym}${c.close.toFixed(2)}</small></td>
      <td class="cyan"><strong>${fmtMoney(aT1, cur)}</strong><br><small class="muted">${Math.round(pT1*100)}% @ ${sSym}${c.tier1.toFixed(2)}</small></td>
      <td class="cyan"><strong>${fmtMoney(aT2, cur)}</strong><br><small class="muted">${Math.round(pT2*100)}% @ ${sSym}${c.tier2.toFixed(2)}</small></td>
      <td class="amber"><strong>${fmtMoney(aT3, cur)}</strong><br><small class="muted">${Math.round(pT3*100)}% @ ${sSym}${c.tier3.toFixed(2)}</small></td>
    `;
    tbody.appendChild(tr);
    lastOrderPlanLines.push(
      `${c.ticker} (${(w * 100).toFixed(1)}% = ${fmtMoney(alloc, cur)}): ` +
      `Market ${fmtMoney(aNow, cur)} @ ${sSym}${c.close.toFixed(2)} | ` +
      `L1 ${fmtMoney(aT1, cur)} @ ${sSym}${c.tier1.toFixed(2)} | ` +
      `L2 ${fmtMoney(aT2, cur)} @ ${sSym}${c.tier2.toFixed(2)} | ` +
      `L3 ${fmtMoney(aT3, cur)} @ ${sSym}${c.tier3.toFixed(2)}`
    );
  });

  document.getElementById('sumTotal').textContent = fmtMoney(budget, cur);
  document.getElementById('sumBuyNow').textContent = fmtMoney(totalNow, cur);
  document.getElementById('sumLimit12').textContent = fmtMoney(totalLim12, cur);
  document.getElementById('sumReserve').textContent = fmtMoney(totalRes, cur);

  // Update visual stacked allocation bar
  const denom = (totalNow + totalLim12 + totalRes) || 1;
  const pctNow = Math.round((totalNow / denom) * 100);
  const pctLim = Math.round((totalLim12 / denom) * 100);
  const pctRes = Math.max(0, 100 - pctNow - pctLim);
  const segNow = document.getElementById('allocSegNow');
  const segLim = document.getElementById('allocSegLim');
  const segRes = document.getElementById('allocSegRes');
  if (segNow) segNow.style.width = `${pctNow}%`;
  if (segLim) segLim.style.width = `${pctLim}%`;
  if (segRes) segRes.style.width = `${pctRes}%`;
  const lblNow = document.getElementById('allocPctNow');
  const lblLim = document.getElementById('allocPctLim');
  const lblRes = document.getElementById('allocPctRes');
  if (lblNow) lblNow.textContent = `${pctNow}%`;
  if (lblLim) lblLim.textContent = `${pctLim}%`;
  if (lblRes) lblRes.textContent = `${pctRes}%`;
}

initBudgetCalculator();
updateTargetWeightSum();

// --- API Client ---
const IS_FILE_PROTOCOL = (window.location.protocol === 'file:');
const API_BASE = IS_FILE_PROTOCOL ? 'http://127.0.0.1:8765' : '';

function apiConnectErrorMessage(featureLabel) {
  if (IS_FILE_PROTOCOL) {
    return `⚠️ กรุณาเปิดผ่าน http://127.0.0.1:8765 เพื่อใช้งาน ${featureLabel}`;
  }
  return `⚠️ ไม่สามารถเชื่อมต่อเซิร์ฟเวอร์ API (${featureLabel}) ได้ในขณะนี้ กรุณาลองใหม่อีกครั้ง`;
}

function requestAdminToken() {
  return new Promise((resolve) => {
    const modal = document.getElementById('tokenModal');
    const input = document.getElementById('adminTokenInput');
    const submitBtn = document.getElementById('tokenSubmitBtn');
    const cancelBtn = document.getElementById('tokenCancelBtn');
    if (!modal || !input || !submitBtn || !cancelBtn) {
      resolve(null);
      return;
    }

    const cleanup = (value) => {
      modal.classList.remove('open');
      input.value = '';
      submitBtn.removeEventListener('click', onSubmit);
      cancelBtn.removeEventListener('click', onCancel);
      modal.removeEventListener('click', onBackdrop);
      input.removeEventListener('keydown', onKeyDown);
      resolve(value);
    };
    const onSubmit = () => {
      const val = input.value.trim();
      cleanup(val || null);
    };
    const onCancel = () => cleanup(null);
    const onBackdrop = (ev) => {
      if (ev.target === modal) cleanup(null);
    };
    const onKeyDown = (ev) => {
      if (ev.key === 'Enter') onSubmit();
      else if (ev.key === 'Escape') onCancel();
    };

    input.value = '';
    modal.classList.add('open');
    submitBtn.addEventListener('click', onSubmit);
    cancelBtn.addEventListener('click', onCancel);
    modal.addEventListener('click', onBackdrop);
    input.addEventListener('keydown', onKeyDown);
    setTimeout(() => input.focus(), 20);
  });
}

async function runBacktestFromApi() {
  const period = document.getElementById('btPeriodSelect').value || '3y';
  const status = document.getElementById('btStatus');
  const btn = document.getElementById('runBtBtn');
  btn.disabled = true;
  status.textContent = `⏳ กำลังจำลอง Backtest (${period})...`;
  try {
    const resp = await fetch(`${API_BASE}/api/backtest?period=${encodeURIComponent(period)}`);
    const data = await resp.json();
    if (!resp.ok) {
      status.textContent = `⚠️ ${data.message || `เซิร์ฟเวอร์ตอบกลับสถานะ ${resp.status}`}`;
      return;
    }
    if (!data || !data.tickers || data.tickers.length === 0) {
      status.textContent = '⚠️ ไม่สามารถดึงข้อมูลย้อนหลังได้ในขณะนี้';
      return;
    }
    backtestLoaded = true;
    const s = data.summary || {};
    const fmtPct = (v) => (v === null || v === undefined) ? 'N/A' : `${v >= 0 ? '+' : ''}${v}%`;
    document.getElementById('btSummaryBar').style.display = 'grid';
    document.getElementById('btTable').style.display = 'table';
    document.getElementById('btFixedRet').textContent = `${fmtPct(s.fixed_return_pct)} (${fmtPct(s.fixed_xirr_pct)}/ปี)`;
    document.getElementById('btSmartRet').textContent = `${fmtPct(s.smart_return_pct)} (${fmtPct(s.smart_xirr_pct)}/ปี)`;
    const alphaEl = document.getElementById('btAlpha');
    alphaEl.textContent = `${fmtPct(s.portfolio_alpha_pct)} (ชนะ ${s.smart_wins}/${s.count})`;
    alphaEl.className = 's-val ' + (s.portfolio_alpha_pct >= 0 ? 'green' : 'red');
    document.getElementById('btMaxDD').textContent = `${s.avg_fixed_max_dd_pct}% → ${s.avg_smart_max_dd_pct}%`;

    const csBox = document.getElementById('btCrossSectionalBox');
    if (data.cross_sectional && csBox) {
      const cs = data.cross_sectional;
      csBox.style.display = 'block';
      document.getElementById('csFixedRet').textContent = `${fmtPct(cs.fixed_return_pct)} (${fmtPct(cs.fixed_xirr_pct)}/ปี)`;
      document.getElementById('csSmartRet').textContent = `${fmtPct(cs.smart_return_pct)} (${fmtPct(cs.smart_xirr_pct)}/ปี)`;
      const csAlphaEl = document.getElementById('csAlpha');
      csAlphaEl.textContent = `${fmtPct(cs.alpha_pct)} (XIRR ${fmtPct(cs.xirr_alpha_pct)})`;
      csAlphaEl.className = 's-val ' + (cs.alpha_pct >= 0 ? 'green' : 'red');
      document.getElementById('csMaxDD').textContent = `${cs.fixed_max_dd_pct}% → ${cs.smart_max_dd_pct}%`;

      // Visual comparison bars (Cross-Sectional Smart vs Equal-Weight Fixed vs S&P 500)
      const barsWrap = document.getElementById('csCompareBars');
      if (barsWrap) {
        const barItems = [
          { label: 'Cross-Sectional Smart DCA', val: cs.smart_return_pct, color: '#22c55e' },
          { label: 'Equal-Weight Fixed DCA', val: cs.fixed_return_pct, color: '#38bdf8' },
        ];
        if (data.benchmark) {
          barItems.push({ label: data.benchmark.label || 'S&P 500 Fixed DCA', val: data.benchmark.fixed_return_pct, color: '#94a3b8' });
        }
        const maxVal = Math.max(1, ...barItems.map(b => Math.abs(b.val || 0)));
        barsWrap.innerHTML = barItems.map(b => {
          const wPct = Math.max(4, Math.min(100, (Math.max(0, b.val || 0) / maxVal) * 100));
          return `
            <div class="bt-bar-row">
              <span class="muted">${b.label}</span>
              <div class="bt-bar-track"><div class="bt-bar-fill" style="width:${wPct.toFixed(1)}%;background:${b.color};"></div></div>
              <strong style="text-align:right;color:${b.color};">${fmtPct(b.val)}</strong>
            </div>
          `;
        }).join('');
      }
    } else if (csBox) {
      csBox.style.display = 'none';
    }

    const benchBox = document.getElementById('btBenchBox');
    if (data.benchmark && benchBox) {
      benchBox.style.display = 'block';
      document.getElementById('btBenchVal').textContent = `${fmtPct(data.benchmark.fixed_return_pct)} (${fmtPct(data.benchmark.fixed_xirr_pct)}/ปี)`;
    } else if (benchBox) {
      benchBox.style.display = 'none';
    }

    const tbody = document.getElementById('btTableBody');
    tbody.innerHTML = '';
    const maxAlpha = Math.max(5, ...data.tickers.map(r => Math.abs(r.alpha_pct || 0)));
    data.tickers.forEach(r => {
      const aClass = r.alpha_pct >= 0 ? 'green' : 'red';
      const barW = Math.max(6, Math.min(100, (Math.abs(r.alpha_pct || 0) / maxAlpha) * 100));
      const barColor = r.alpha_pct >= 0 ? '#22c55e' : '#f87171';
      const tr = document.createElement('tr');
      tr.innerHTML = `
        <td><strong class="cyan">${r.ticker}</strong></td>
        <td><small class="muted">${r.start_date} → ${r.end_date}</small></td>
        <td>${fmtPct(r.fixed_return_pct)}<br><small class="muted">XIRR ${fmtPct(r.fixed_xirr_pct)}/ปี</small></td>
        <td class="green"><strong>${fmtPct(r.smart_return_pct)}</strong><br><small class="muted">XIRR ${fmtPct(r.smart_xirr_pct)}/ปี</small></td>
        <td class="${aClass}"><strong>${fmtPct(r.alpha_pct)}</strong><br><small class="muted">XIRR ${fmtPct(r.xirr_alpha_pct)}</small><div class="alpha-bar-track"><div class="alpha-bar-fill" style="width:${barW.toFixed(0)}%;background:${barColor};"></div></div></td>
        <td>${r.fixed_avg_cost.toFixed(2)} → <strong>${r.smart_avg_cost.toFixed(2)}</strong></td>
        <td>${r.fixed_max_dd_pct}% → <strong class="cyan">${r.smart_max_dd_pct}%</strong></td>
        <td>${r.dip_deployments} ครั้ง</td>
      `;
      tbody.appendChild(tr);
    });
    const asm = data.assumptions || {};
    const feePct = ((asm.fee_bps ?? 10) / 100).toFixed(2);
    const yieldPct = asm.cash_annual_yield_pct ?? 3.0;
    const capMo = asm.max_reserve_months ?? 2.0;
    const cacheTag = data.cached ? ' · แคช' : '';
    status.textContent = `✅ จำลองย้อนหลังสำเร็จ (${data.period}${cacheTag} · Core DCA + เพดานสำรอง ${capMo} เดือน + ATR 3 ไม้ · ค่าธรรมเนียม ${feePct}% · ดอกเบี้ยเงินสด ${yieldPct}%/ปี)`;
  } catch (err) {
    status.textContent = apiConnectErrorMessage('Backtest');
  } finally {
    btn.disabled = false;
  }
}

async function addStockFromInput() {
  const inp = document.getElementById('newTickerInput');
  const raw = (inp.value || '').trim().toUpperCase();
  if (!raw) return;
  await callPortfolioApi('/api/add', { tickers: raw });
}

async function quickAdd(tkr) {
  document.getElementById('newTickerInput').value = tkr;
  await callPortfolioApi('/api/add', { tickers: tkr });
}

async function removeStock(tkr) {
  if (!confirm(`ต้องการลบหุ้น ${tkr} ออกจากหน้า Dashboard ใช่หรือไม่?`)) return;
  await callPortfolioApi('/api/remove', { tickers: tkr });
}

async function refreshAllPrices() {
  await callPortfolioApi('/api/refresh', {});
}

async function saveMyHoldings() {
  const rows = document.querySelectorAll('#holdingsTable tbody tr[data-holding-ticker]');
  const holdings = [];
  rows.forEach(tr => {
    const ticker = tr.getAttribute('data-holding-ticker');
    const shares = parseFloat(tr.querySelector('[data-field="shares"]')?.value || '0') || 0;
    const avg_cost = parseFloat(tr.querySelector('[data-field="avg_cost"]')?.value || '0') || 0;
    const target_weight_pct = parseFloat(tr.querySelector('[data-field="target_weight_pct"]')?.value || '0') || 0;
    if (ticker) holdings.push({ ticker, shares, avg_cost, target_weight_pct });
  });
  await callPortfolioApi('/api/holdings', { holdings });
}

function showToast(text, isSuccess = false) {
  const t = document.getElementById('toastBanner');
  if (!t) return;
  t.textContent = text;
  t.style.borderColor = isSuccess ? 'rgba(34,197,94,0.6)' : 'rgba(56,189,248,0.5)';
  t.classList.add('show');
}

function hideToast() {
  const t = document.getElementById('toastBanner');
  if (t) t.classList.remove('show');
}

async function callPortfolioApi(path, payload) {
  const btn = document.getElementById('addStockBtn');
  const refBtn = document.getElementById('refreshBtn');
  const msg = document.getElementById('addStatusMsg');
  if (btn) btn.disabled = true;
  if (refBtn) { refBtn.disabled = true; refBtn.textContent = '⏳ กำลังอัปเดต...'; }
  if (msg) msg.textContent = '⏳ กำลังอัปเดตข้อมูลและบทวิเคราะห์ AI...';
  showToast('⏳ กำลังดึงราคาล่าสุดและซิงก์ข้อมูล...');
  try {
    const headers = { 'Content-Type': 'application/json' };
    const savedToken = sessionStorage.getItem('smart_dca_admin_token');
    if (savedToken) headers['X-API-Key'] = savedToken;

    let resp = await fetch(API_BASE + path, {
      method: 'POST',
      headers,
      body: JSON.stringify(payload),
    });
    if (resp.status === 401) {
      hideToast();
      const tok = await requestAdminToken();
      if (!tok) {
        if (msg) msg.textContent = '';
        if (btn) btn.disabled = false;
        if (refBtn) { refBtn.disabled = false; refBtn.textContent = '🔄 ดึงราคาล่าสุด'; }
        return;
      }
      showToast('⏳ กำลังดึงราคาล่าสุดและซิงก์ข้อมูล...');
      sessionStorage.setItem('smart_dca_admin_token', tok);
      headers['X-API-Key'] = tok;
      resp = await fetch(API_BASE + path, {
        method: 'POST',
        headers,
        body: JSON.stringify(payload),
      });
    }
    const data = await resp.json();
    if (!data.ok) {
      if (resp.status === 401) sessionStorage.removeItem('smart_dca_admin_token');
      alert(data.message || 'เกิดข้อผิดพลาด');
      if (msg) msg.textContent = '';
      if (btn) btn.disabled = false;
      if (refBtn) { refBtn.disabled = false; refBtn.textContent = '🔄 ดึงราคาล่าสุด'; }
      hideToast();
      return;
    }
    if (msg) msg.textContent = '✅ สำเร็จ! กำลังรีโหลด...';
    showToast('✅ อัปเดตสำเร็จ! กำลังรีโหลดหน้าเว็บ...', true);
    setTimeout(() => window.location.reload(), 300);
  } catch (err) {
    if (msg) msg.textContent = '';
    if (btn) btn.disabled = false;
    if (refBtn) { refBtn.disabled = false; refBtn.textContent = '🔄 ดึงราคาล่าสุด'; }
    hideToast();
    alert(apiConnectErrorMessage('เพิ่ม/ลบหุ้น หรืออัปเดตราคา'));
  }
}
