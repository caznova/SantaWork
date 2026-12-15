(function () {
  const POLL_MS = 3000;

  const bossMetaEl = document.getElementById('boss-meta');
  const swarmLineEl = document.getElementById('swarm-line');
  const btnWake = document.getElementById('btn-wake');
  const btnWakeCard = document.getElementById('btn-wake-card');
  const btnReload = document.getElementById('btn-reload');
  const btnOpenBrowser = document.getElementById('btn-open-browser');
  const btnOpenCard = document.getElementById('btn-open-card');
  const tabDashboard = document.getElementById('tab-dashboard');
  const tabCompact = document.getElementById('tab-compact');
  const viewDashboard = document.getElementById('view-dashboard');
  const viewCompact = document.getElementById('view-compact');
  const offlineCard = document.getElementById('offline-card');
  const dashboardFrame = document.getElementById('dashboard-frame');
  const workerBadge = document.getElementById('worker-badge');
  const gitBadge = document.getElementById('git-badge');
  const workersList = document.getElementById('workers-list');
  const poolsList = document.getElementById('pools-list');
  const projectsList = document.getElementById('projects-list');

  let activeView = 'dashboard';
  let frameLoadedUrl = '';
  let inFlight = false;

  function apiFetch(url, options) {
    if (window.sidecar && typeof window.sidecar.fetch === 'function') {
      return window.sidecar.fetch(url, options);
    }
    return fetch(url, options);
  }

  function currentConversationId() {
    if (window.sidecar && window.sidecar.conversationId) {
      return window.sidecar.conversationId;
    }
    const params = new URLSearchParams(window.location.search);
    return params.get('conversationId') || '';
  }

  function setActiveView(view) {
    activeView = view;
    const isDash = view === 'dashboard';
    tabDashboard.classList.toggle('active', isDash);
    tabDashboard.setAttribute('aria-selected', String(isDash));
    tabCompact.classList.toggle('active', !isDash);
    tabCompact.setAttribute('aria-selected', String(!isDash));
    viewDashboard.classList.toggle('hidden', !isDash);
    viewCompact.classList.toggle('hidden', isDash);
  }

  tabDashboard.addEventListener('click', () => setActiveView('dashboard'));
  tabCompact.addEventListener('click', () => setActiveView('compact'));

  function renderBand(band, dashboardUrl) {
    const parts = [];
    if (band.label) parts.push(band.label);
    if (band.offline) parts.push('dashboard offline');
    if (band.noSwarmRunning) parts.push('no swarm running');
    if (band.subagentCount > 0) {
      parts.push(`${band.subagentCount} subagent${band.subagentCount > 1 ? 's' : ''}`);
    }
    if (band.staleSec !== null && band.staleSec !== undefined) {
      parts.push(`stale ${band.staleSec}s`);
    }
    bossMetaEl.textContent = parts.length ? ` · ${parts.join(' · ')}` : '';

    if (band.swarmLine) {
      swarmLineEl.textContent = band.swarmLine;
      swarmLineEl.classList.remove('hidden');
    } else {
      swarmLineEl.textContent = '';
      swarmLineEl.classList.add('hidden');
    }

    btnWake.classList.toggle('hidden', !band.offline);
    offlineCard.classList.toggle('hidden', !band.offline);
    dashboardFrame.classList.toggle('hidden', Boolean(band.offline));

    if (!band.offline && dashboardUrl && frameLoadedUrl !== dashboardUrl) {
      frameLoadedUrl = dashboardUrl;
      dashboardFrame.src = `${dashboardUrl}/`;
    }
  }

  function clearAndFill(container, rows, emptyText) {
    container.textContent = '';
    if (!rows.length) {
      container.classList.add('empty-hint');
      container.textContent = emptyText;
      return;
    }
    container.classList.remove('empty-hint');
    for (const node of rows) container.appendChild(node);
  }

  function makeRow(leftText, rightText, rightClass) {
    const row = document.createElement('div');
    row.className = 'row-item';
    const left = document.createElement('span');
    left.className = 'row-title';
    left.textContent = leftText;
    const right = document.createElement('span');
    right.className = rightClass || 'mono-pill';
    right.textContent = rightText;
    row.appendChild(left);
    row.appendChild(right);
    return row;
  }

  function renderCompact(summary) {
    const workers = Array.isArray(summary?.workers) ? summary.workers : [];
    const liveCount = workers.filter(w => ['running', 'active'].includes(String(w.status || '').toLowerCase())).length;
    if (liveCount > 0) {
      workerBadge.textContent = String(liveCount);
      workerBadge.classList.remove('hidden');
    } else {
      workerBadge.classList.add('hidden');
    }

    gitBadge.textContent = summary?.git?.branch ? `${summary.git.branch}@${summary.git.head || ''}` : '';

    clearAndFill(
      workersList,
      workers.map(w => {
        const st = String(w.status || 'pending').toLowerCase();
        const cls = st === 'running' || st === 'active' ? 'mono-pill status-running'
          : st === 'completed' ? 'mono-pill status-completed' : 'mono-pill';
        return makeRow(
          `${w.title || w.id} ${w.model ? `(${w.model})` : ''}`,
          String(w.status || 'pending').toUpperCase(),
          cls
        );
      }),
      'No active or recent swarm tasks.'
    );

    const pools = Array.isArray(summary?.pools) ? summary.pools : [];
    clearAndFill(
      poolsList,
      pools.map(p => {
        const count = Array.isArray(p.models) ? p.models.length : (Array.isArray(p.cards) ? p.cards.length : 0);
        const state = p.enabled === false ? 'off' : 'enabled';
        return makeRow(
          `${p.name || p.mode || 'pool'}${p.effort ? ` · effort=${p.effort}` : ''}`,
          `${state} · ${count} entries`,
          'mono-pill'
        );
      }),
      'No pool configuration available.'
    );

    const projects = Array.isArray(summary?.projects) ? summary.projects : [];
    const projRows = [];
    for (const proj of projects) {
      for (const b of proj.bosses || []) {
        projRows.push(makeRow(
          `[${proj.name}] 👑 ${b.label}`,
          `${b.children_count || 0} child(ren)`,
          'mono-pill'
        ));
      }
    }
    clearAndFill(projectsList, projRows, 'No active project bosses.');
  }

  async function poll() {
    if (inFlight) return;
    inFlight = true;
    try {
      const convId = currentConversationId();
      const qs = convId ? `?conversationId=${encodeURIComponent(convId)}` : '';
      const res = await apiFetch(`/api/role-state${qs}`, { method: 'GET' });
      if (!res.ok) return;
      const data = await res.json();
      if (data && data.band) {
        renderBand(data.band, data.dashboardUrl);
        renderCompact(data.summary);
      }
    } catch {
      renderBand({
        offline: true,
        label: null,
        staleSec: null,
        subagentCount: 0,
        noSwarmRunning: false,
        swarmLine: null,
      }, '');
    } finally {
      inFlight = false;
    }
  }

  async function wakeDashboard() {
    btnWake.disabled = true;
    btnWakeCard.disabled = true;
    try {
      await apiFetch('/api/wake-dashboard', { method: 'POST', body: '{}' });
      frameLoadedUrl = '';
      await poll();
    } finally {
      btnWake.disabled = false;
      btnWakeCard.disabled = false;
    }
  }

  async function openInBrowser() {
    try {
      await apiFetch('/api/open-browser', { method: 'POST', body: '{}' });
    } catch { /* ignore */ }
  }

  btnWake.addEventListener('click', wakeDashboard);
  btnWakeCard.addEventListener('click', wakeDashboard);
  btnOpenBrowser.addEventListener('click', openInBrowser);
  btnOpenCard.addEventListener('click', openInBrowser);
  btnReload.addEventListener('click', () => {
    if (frameLoadedUrl) {
      dashboardFrame.src = `${frameLoadedUrl}/?t=${Date.now()}`;
    }
    poll();
  });

  poll();
  setInterval(poll, POLL_MS);
})();
