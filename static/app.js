const fmt = {
  tokens: n => n >= 1_000_000 ? (n/1_000_000).toFixed(2)+'M' : n >= 1_000 ? (n/1_000).toFixed(1)+'K' : String(n||0),
  usd: n => n == null ? '—' : '$'+Number(n).toFixed(2),
  pct: n => Number(n||0).toFixed(0)+'%',
};

const charts = {};

function chartDefaults(type) {
  return {
    type,
    options: {
      responsive: true,
      maintainAspectRatio: true,
      plugins: { legend: { labels: { color: '#7a7f9a', font: { size: 11 } } } },
      scales: type === 'line' || type === 'bar' ? {
        x: { ticks: { color: '#7a7f9a', font: { size: 10 } }, grid: { color: '#2e3350' } },
        y: { ticks: { color: '#7a7f9a', font: { size: 10 } }, grid: { color: '#2e3350' }, beginAtZero: true }
      } : {}
    }
  };
}

function makeOrUpdate(id, config) {
  if (charts[id]) charts[id].destroy();
  charts[id] = new Chart(document.getElementById(id).getContext('2d'), config);
}

// ── Auth ─────────────────────────────────────────────────────────────────────

function fmtTime(iso) {
  return new Date(iso).toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' });
}

async function checkAuth() {
  const res = await fetch('/api/auth/status').then(r => r.json());
  const el = document.getElementById('authStatus');
  if (res.authenticated) {
    const name = res.browser ? res.browser.charAt(0).toUpperCase() + res.browser.slice(1) : 'Browser';
    el.textContent = `● ${name} session active`;
    el.style.color = '#56cfa8';
  } else if (res.remote) {
    el.textContent = `● Claude.ai usage from ${res.remote.machine}` + (res.remote.error ? ' (last fetch failed)' : '');
    el.style.color = res.remote.error ? '#e0a050' : '#56cfa8';
  } else {
    el.textContent = '● Log into claude.ai in Firefox or Chrome to enable web sync';
    el.style.color = '#e0a050';
  }
}

// ── Sync ─────────────────────────────────────────────────────────────────────

function showSyncStatus(message, kind) {
  const el = document.getElementById('syncStatus');
  el.textContent = message;
  el.className = `sync-status ${kind}`;
  el.style.display = '';
}

async function runSync() {
  const res = await fetch('/api/sync', { method: 'POST' });
  if (!res.ok) throw new Error(`the hub returned HTTP ${res.status}`);
  const { local, web, remote } = await res.json();

  const logs = `Local logs scanned (${local.new} new, ${local.updated} updated).`;
  if (!web.error) {
    showSyncStatus(`${logs} Claude.ai usage updated.`, 'success');
  } else if (remote?.error) {
    showSyncStatus(`${logs} ${remote.machine} couldn't fetch claude.ai usage on ${fmtTime(remote.fetched_at)}: ${remote.error}.`, 'warning');
  } else if (remote) {
    showSyncStatus(`${logs} Claude.ai usage comes from ${remote.machine}, last fetched ${fmtTime(remote.fetched_at)}.`, 'success');
  } else {
    showSyncStatus(`${logs} Claude.ai usage not updated: ${web.error}.`, 'warning');
  }
  document.getElementById('lastSync').textContent =
    'Last synced: ' + new Date().toLocaleTimeString();
}

document.getElementById('syncBtn').addEventListener('click', async () => {
  const btn = document.getElementById('syncBtn');
  btn.disabled = true;
  btn.textContent = 'Syncing…';
  try {
    try {
      await runSync();
    } catch (e) {
      showSyncStatus(`Sync failed: ${e.message}`, 'error');
      return;
    }
    await Promise.all([checkAuth(), loadAll()]);
  } finally {
    btn.disabled = false;
    btn.textContent = 'Sync Now';
  }
});

// ── Web Usage Bars ────────────────────────────────────────────────────────────

async function loadWebUsage() {
  const res = await fetch('/api/web-usage/latest');
  if (!res.ok) return;
  const data = await res.json();
  if (!data.timestamp) return;  // nothing fetched from claude.ai yet

  document.getElementById('webUsageSection').style.display = '';
  document.getElementById('webUsageSource').textContent =
    `from claude.ai${data.machine ? ` via ${data.machine}` : ''}, as of ${fmtTime(data.fetched_at)}`;

  const container = document.getElementById('usageBars');
  container.innerHTML = '';
  (data.bars || []).forEach(bar => {
    const pct = Math.min(bar.percentage, 100);
    const fillClass = pct >= 90 ? 'danger' : pct >= 70 ? 'warning' : '';
    container.insertAdjacentHTML('beforeend', `
      <div class="usage-bar-row">
        <div class="usage-bar-header">
          <span class="usage-bar-label">${bar.label}</span>
          <span class="usage-bar-pct">${pct}% used</span>
        </div>
        <div class="usage-bar-track">
          <div class="usage-bar-fill ${fillClass}" style="width:${pct}%"></div>
        </div>
        ${bar.resetInfo ? `<div class="usage-bar-reset">${bar.resetInfo}</div>` : ''}
      </div>
    `);
  });

  if (data.reset_date) {
    document.getElementById('resetDate').textContent = data.reset_date;
  }
}

// ── Summary Cards ─────────────────────────────────────────────────────────────

async function loadSummary() {
  const data = await fetch('/api/stats/summary').then(r => r.json());
  const m = data.thisMonth || {};
  document.getElementById('monthTokens').textContent = fmt.tokens(m.tokens);
  document.getElementById('monthCost').textContent = fmt.usd(m.api_cost);
  document.getElementById('monthSessions').textContent = m.sessions ?? '—';

  // Rolling 30-day projection card
  const p = data.projected || {};
  if (p.projected_30d_api_cost != null) {
    const proj = p.projected_30d_api_cost;
    document.getElementById('projectedCost').textContent = fmt.usd(proj);

    // Pick the active plan comparison for the sub-label.
    // savings_30d = plan_price - api_cost
    //   negative → API costs MORE  → plan is the better deal (green)
    //   positive → API costs LESS  → API is the better deal (amber)
    const cmp = p.plan_comparisons?.[p.active_plan];
    if (cmp) {
      const savings       = cmp.savings_30d;
      const planIsCheaper = savings < 0;
      const amount        = fmt.usd(Math.abs(savings));
      const color         = planIsCheaper ? '#56cfa8' : '#e0a050';
      const delta         = planIsCheaper
        ? `${cmp.label} saves ${amount} vs. API tokens`
        : `API tokens save ${amount} vs. ${cmp.label}`;
      document.getElementById('projectedSavingsSub').innerHTML =
        `${cmp.label} (${fmt.usd(cmp.monthly_usd)}/mo) vs. API at current usage rate — <span style="color:${color};font-weight:600">${delta}</span>`;
    } else {
      document.getElementById('projectedSavingsSub').textContent = 'projected API token cost at current usage rate';
    }

    // Bar = projection confidence: how many of the 14-day window had active sessions
    const confidence = Math.min(((p.days_with_data || 0) / (p.window_days || 14)) * 100, 100);
    const confidenceColor = confidence >= 50 ? 'var(--accent2)' : '#e0a050';
    const bar = document.getElementById('projectedBar');
    bar.style.width = confidence + '%';
    bar.style.background = confidenceColor;

    const dayLabel = p.days_with_data === 1 ? 'day' : 'days';
    const daysEl = document.getElementById('projectedDays');
    daysEl.textContent = p.days_with_data
      ? `projection confidence: ${p.days_with_data} active ${dayLabel} of last ${p.window_days}`
      : 'no data yet — sync to begin tracking';
    daysEl.style.color = confidenceColor;
  }
}

// ── Plan Comparison ───────────────────────────────────────────────────────────

async function loadPlanComparison() {
  const data = await fetch('/api/plan-comparison').then(r => r.json());
  const apiEq = data.this_month_api_equivalent || 0;

  // Find cheapest plan for user
  let bestPlan = null, bestSavings = -Infinity;
  Object.entries(data.plans || {}).forEach(([name, plan]) => {
    if (!plan.api_is_cheaper && plan.savings_vs_api > bestSavings) {
      bestSavings = plan.savings_vs_api;
      bestPlan = name;
    }
  });

  // Savings card
  if (bestPlan && bestSavings > 0) {
    document.getElementById('planSavings').textContent = fmt.usd(bestSavings);
    document.getElementById('planSavingsSub').textContent = `saved with ${bestPlan} vs. API`;
  } else {
    document.getElementById('planSavings').textContent = fmt.usd(Math.abs(apiEq));
    document.getElementById('planSavingsSub').textContent = 'est. API cost this month';
  }

  // Plan table
  const tbody = document.getElementById('planTableBody');
  tbody.innerHTML = '';
  Object.entries(data.plans || {}).forEach(([name, plan]) => {
    const cheaper = plan.api_is_cheaper;
    tbody.insertAdjacentHTML('beforeend', `
      <tr>
        <td>${name}</td>
        <td>${fmt.usd(plan.monthly_usd)}/mo</td>
        <td>${fmt.usd(apiEq)}</td>
        <td class="${cheaper ? 'verdict-bad' : 'verdict-good'}">
          ${cheaper
            ? `API cheaper by ${fmt.usd(plan.monthly_usd - apiEq)}`
            : `Saving ${fmt.usd(plan.savings_vs_api)}/mo`}
        </td>
      </tr>
    `);
  });
}

// ── Charts ────────────────────────────────────────────────────────────────────

async function loadDailyCharts() {
  const rows = await fetch('/api/stats/daily').then(r => r.json());
  const labels = rows.map(r => r.date.slice(5));  // MM-DD
  const tokens = rows.map(r => r.tokens || 0);
  const costs = rows.map(r => +(r.api_cost || 0).toFixed(4));

  makeOrUpdate('dailyTokenChart', {
    ...chartDefaults('bar'),
    data: {
      labels,
      datasets: [{ label: 'Tokens', data: tokens, backgroundColor: '#7c6ee680', borderColor: '#7c6ee6', borderWidth: 1 }]
    }
  });

  makeOrUpdate('dailyCostChart', {
    ...chartDefaults('line'),
    data: {
      labels,
      datasets: [{ label: 'API Cost ($)', data: costs, borderColor: '#56cfa8', backgroundColor: '#56cfa820', tension: 0.4, fill: true, pointRadius: 2 }]
    }
  });
}

async function loadModelChart() {
  const rows = await fetch('/api/stats/models').then(r => r.json());
  if (!rows.length) return;
  makeOrUpdate('modelChart', {
    ...chartDefaults('doughnut'),
    data: {
      labels: rows.map(r => (r.model || 'unknown').replace('claude-', '').replace(/-\d{8}$/, '')),
      datasets: [{ data: rows.map(r => r.tokens), backgroundColor: ['#7c6ee6','#56cfa8','#e0a050','#e05c6b','#6eb4e6'] }]
    }
  });
}

async function loadProjectChart() {
  const rows = await fetch('/api/stats/projects').then(r => r.json());
  if (!rows.length) return;
  const top = rows.slice(0, 8);
  makeOrUpdate('projectChart', {
    ...chartDefaults('bar'),
    data: {
      labels: top.map(r => r.project_name || 'unknown'),
      datasets: [{ label: 'Tokens', data: top.map(r => r.tokens), backgroundColor: '#7c6ee680', borderColor: '#7c6ee6', borderWidth: 1 }]
    },
    options: {
      ...chartDefaults('bar').options,
      indexAxis: 'y',
    }
  });
}

// ── Usage Limits table ────────────────────────────────────────────────────────

async function loadLimitsTable() {
  const res = await fetch('/api/web-usage/latest');
  if (!res.ok) return;
  const data = await res.json();
  const bars = data.bars || [];
  if (!bars.length) return;

  document.getElementById('limitsSection').style.display = '';
  const tbody = document.getElementById('limitsTableBody');
  tbody.innerHTML = '';

  bars.forEach(bar => {
    const pct = Math.min(bar.percentage || 0, 100);
    const cls = pct >= 90 ? 'danger' : pct >= 70 ? 'warn' : '';
    tbody.insertAdjacentHTML('beforeend', `
      <tr>
        <td>${bar.label}</td>
        <td><span class="limit-pct ${cls}">${pct}%</span></td>
        <td>
          <div class="limit-bar-track">
            <div class="limit-bar-fill ${cls}" style="width:${pct}%"></div>
          </div>
        </td>
        <td class="limit-reset">${bar.resetInfo || '—'}</td>
      </tr>
    `);
  });
}

// ── Plan badge + selector ─────────────────────────────────────────────────────

const PLAN_LABELS = { Pro: 'Pro Plan', Max5: 'Max Plan (5×)', Max20: 'Max Plan (20×)' };

async function loadPlan() {
  const data = await fetch('/api/plan').then(r => r.json());
  const badge = document.getElementById('planBadge');

  if (data.plan) {
    badge.textContent = PLAN_LABELS[data.plan] || data.plan;
    // Dim badge if user-selected rather than API-detected (less confident)
    badge.style.opacity = data.detected ? '1' : '0.75';
    badge.title = data.detected
      ? `Auto-detected from claude.ai API. Click to override.`
      : `Manually set. Click to change.`;
  } else {
    badge.textContent = 'Select Plan';
    badge.style.opacity = '1';
    showPlanModal();
  }
  return data;
}

function showPlanModal() {
  document.getElementById('planModal').style.display = 'flex';
}

function hidePlanModal() {
  document.getElementById('planModal').style.display = 'none';
}

document.getElementById('planBadge').addEventListener('click', showPlanModal);

document.getElementById('planModal').addEventListener('click', e => {
  if (e.target === document.getElementById('planModal')) hidePlanModal();
});

document.querySelectorAll('.plan-option').forEach(btn => {
  btn.addEventListener('click', async () => {
    const plan = btn.dataset.plan;
    await fetch('/api/plan', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ plan }),
    });
    hidePlanModal();
    loadPlan();
    loadPlanComparison();
  });
});

// ── Billing History ───────────────────────────────────────────────────────────

function fmtBillingDate(iso) {
  if (!iso) return '—';
  const d = new Date(iso + 'T00:00:00');
  return d.toLocaleDateString('en-US', { month: 'short', day: 'numeric', year: 'numeric' });
}

function renderBillingPeriods(periods) {
  const tbody = document.getElementById('billingTableBody');
  tbody.innerHTML = '';

  let totalTokens = 0, totalApiCost = 0, totalPlanCost = 0, totalSavings = 0;
  let hasPaidComplete = false;

  periods.forEach(p => {
    const isFreePlan = p.period === 0;
    const isCurrent  = p.end === null && p.period > 0;
    const startStr   = p.start ? fmtBillingDate(p.start) : 'beginning';
    const endStr     = p.end   ? fmtBillingDate(p.end)   : 'today';
    const dateRange  = `${startStr} – ${endStr}`;

    const savingsCell = isFreePlan
      ? '—'
      : isCurrent
        ? '<span class="billing-ongoing">(ongoing)</span>'
        : p.savings != null
          ? `<span class="${p.savings >= 0 ? 'verdict-good' : 'verdict-bad'}">${fmt.usd(p.savings)}</span>`
          : '—';

    const planCostCell = p.plan_cost != null ? fmt.usd(p.plan_cost) : '—';

    tbody.insertAdjacentHTML('beforeend', `
      <tr>
        <td>${p.label}</td>
        <td style="color:var(--muted);font-size:12px">${dateRange}</td>
        <td>${fmt.tokens(p.tokens)}</td>
        <td>${fmt.usd(p.api_cost)}</td>
        <td>${planCostCell}</td>
        <td>${savingsCell}</td>
      </tr>
    `);

    if (!isFreePlan && !isCurrent) {
      totalTokens   += p.tokens    || 0;
      totalApiCost  += p.api_cost  || 0;
      totalPlanCost += p.plan_cost || 0;
      totalSavings  += p.savings   || 0;
      hasPaidComplete = true;
    }
  });

  if (hasPaidComplete) {
    tbody.insertAdjacentHTML('beforeend', `
      <tr class="billing-totals-row">
        <td>Total (paid)</td>
        <td></td>
        <td>${fmt.tokens(totalTokens)}</td>
        <td>${fmt.usd(totalApiCost)}</td>
        <td>${fmt.usd(totalPlanCost)}</td>
        <td><span class="${totalSavings >= 0 ? 'verdict-good' : 'verdict-bad'}">${fmt.usd(totalSavings)}</span></td>
      </tr>
    `);
  }
}

async function loadBillingPeriods() {
  const settingRes = await fetch('/api/settings/billing-start-date').then(r => r.json());
  const bannerSetup = document.getElementById('billingBannerSetup');
  const bannerSet   = document.getElementById('billingBannerSet');
  const table       = document.getElementById('billingTable');
  const noDate      = document.getElementById('billingNoDate');

  if (!settingRes.billing_start_date) {
    bannerSetup.style.display = '';
    bannerSet.style.display   = 'none';
    table.style.display       = 'none';
    noDate.style.display      = '';
    return;
  }

  bannerSetup.style.display = 'none';
  bannerSet.style.display   = '';
  table.style.display       = '';
  noDate.style.display      = 'none';

  document.getElementById('billingStartInput').value = settingRes.billing_start_date;
  document.getElementById('billingBannerDate').textContent = fmtBillingDate(settingRes.billing_start_date);

  const periods = await fetch('/api/stats/billing-periods').then(r => r.json());
  renderBillingPeriods(periods);
}

document.addEventListener('DOMContentLoaded', () => {
  document.getElementById('billingStartSave').addEventListener('click', async () => {
    const val = document.getElementById('billingStartInput').value;
    if (!val) return;
    const res = await fetch('/api/settings/billing-start-date', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ date: val }),
    });
    if (res.ok) loadBillingPeriods();
  });

  document.getElementById('billingBannerEdit').addEventListener('click', e => {
    e.preventDefault();
    document.getElementById('billingBannerSetup').style.display = '';
    document.getElementById('billingBannerSet').style.display   = 'none';
  });
});

// ── Boot ─────────────────────────────────────────────────────────────────────

async function loadAll() {
  await Promise.all([
    loadWebUsage(),
    loadSummary(),
    loadPlan(),
    loadLimitsTable(),
    loadPlanComparison(),
    loadDailyCharts(),
    loadModelChart(),
    loadProjectChart(),
    loadBillingPeriods(),
  ]);
}

checkAuth();
loadAll();
// Auto-refresh every 5 min
setInterval(loadAll, 5 * 60 * 1000);
