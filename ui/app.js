// U.L.T.R.O.N Sci-Fi HUD Client Script
(function () {
  'use strict';

  // Per-launch HUD auth token: handed over in the URL fragment (#token=...), never served by the
  // server. Kept in sessionStorage so reloads work, and stripped from the address bar immediately.
  // R-2: the browser command line carries only a single-use boot nonce (#boot=...), which the server
  // swaps for the real token once (synchronous so the token exists before any request fires).
  const hashParams = new URLSearchParams(location.hash.slice(1));
  let fragToken = hashParams.get('token');
  const bootNonce = hashParams.get('boot');
  if (bootNonce && !fragToken) {
    try {
      const xhr = new XMLHttpRequest();
      xhr.open('POST', '/session', false);
      xhr.setRequestHeader('Content-Type', 'application/json');
      xhr.send(JSON.stringify({ nonce: bootNonce }));
      if (xhr.status === 200) fragToken = JSON.parse(xhr.responseText).token;
    } catch (err) { /* nonce already used: fall back to sessionStorage */ }
  }
  if (fragToken) sessionStorage.setItem('hud-token', fragToken);
  if (fragToken || bootNonce) history.replaceState(null, '', location.pathname + location.search);
  const HUD_TOKEN = sessionStorage.getItem('hud-token') || '';

  // DOM Elements
  const byId = (id) => document.getElementById(id);
  const setText = (id, text) => { const el = byId(id); if (el.textContent !== text) el.textContent = text; };
  const coreStatusTextEl = byId('core-status-text');
  const commandFormEl = byId('command-form');
  const commandInputEl = byId('command-input');
  const chatMessagesEl = byId('chat-messages');

  function api(path, method, body) {
    const headers = { 'X-HUD-Token': HUD_TOKEN };
    if (body) headers['Content-Type'] = 'application/json';
    return fetch(path, { method: method || 'GET', cache: 'no-store', headers: headers, body: body ? JSON.stringify(body) : undefined });
  }
  const sendCommand = (text) => api('/command', 'POST', { command: text });

  let currentLogs = [];
  let currentTimes = [];
  let lastStatus = {};

  // 1. Clock and date
  function updateClock() {
    const now = new Date();
    setText('hud-clock', now.toLocaleTimeString('en-GB'));
    setText('hud-date', now.toLocaleDateString('en-US', { weekday: 'long', month: 'long', day: 'numeric', year: 'numeric' }));
  }
  setInterval(updateClock, 1000);
  updateClock();

  const shortTime = () => new Date().toLocaleTimeString('en-GB', { hour: '2-digit', minute: '2-digit' });

  // Notifications: toasts received while this page is open, plus current health problems.
  const notices = [];
  let healthNotices = [];
  function miniRow(text, right, className) {
    const row = document.createElement('div');
    row.className = 'mini-row ' + (className || '');
    const label = document.createElement('span');
    label.textContent = text; label.title = text; label.dir = 'auto';
    row.append(label);
    if (right) row.append(right);
    return row;
  }
  function fillNotices(el) {
    const rows = healthNotices.concat(notices).map((n) => {
      const time = document.createElement('time');
      time.textContent = n.time || '';
      return miniRow(n.text, time, n.level);
    });
    el.replaceChildren(...(rows.length ? rows : [miniRow('No notifications', null, 'empty')]));
  }
  function renderNotices() {
    fillNotices(byId('notice-list'));
    const count = healthNotices.length + notices.length;
    byId('notice-count').hidden = !count;
    setText('notice-count', String(count));
    if (openList === 'notices') fillNotices(byId('list-body'));
  }
  function addNotice(text, level) {
    notices.unshift({ text: text, level: level || 'info', time: shortTime() });
    notices.length = Math.min(notices.length, 30);
    renderNotices();
  }
  let healthSignature = null;
  function renderHealth(health) {
    const problems = health.filter((i) => i.severity !== 'info');
    const signature = problems.map((i) => i.message).join('|');
    if (signature === healthSignature) return;
    healthSignature = signature;
    healthNotices = problems.map((i) => ({ text: i.message, level: i.severity }));
    renderNotices();
  }

  // Silent toast for scheduler events; each toast id is shown once (first poll only records it).
  let lastToastId = null;
  function popToast(text) {
    const el = document.createElement('div');
    el.className = 'ultron-toast';
    el.textContent = text;
    document.body.appendChild(el);
    setTimeout(() => el.remove(), 8000);
  }
  function showToast(toast) {
    // No toast yet still counts as the first poll, otherwise the first real one would only be recorded.
    const id = toast ? toast.id : 0;
    if (lastToastId === null || id === lastToastId) { lastToastId = id; return; }
    lastToastId = id;
    if (!toast) return;
    popToast(toast.text);
    addNotice(toast.text);
  }

  // 2. Fetch Status and Live Hardware Metrics
  async function fetchStatus() {
    try {
      const response = await fetch('/status?t=' + Date.now(), {
        cache: 'no-store',
        headers: { Accept: 'application/json', 'X-HUD-Token': HUD_TOKEN },
      });

      if (!response.ok) return;

      const data = await response.json();
      failures = 0;
      lastStatus = data;
      if ((data.state || '').trim().toLowerCase() === 'offline') {
        goOffline();
        return;
      }
      renderState(data.state || 'Idle');
      renderServices(data);
      renderMetrics(data.metrics || data);
      renderLogs(data.logs || [], data.log_times || []);
      renderHealth(data.health || []);
      renderTasks();
      setText('display-ai-voice', data.voice || '-');
      setText('response-time', data.response_s === undefined ? '--' : `${data.response_s}s`);
      showToast(data.toast);

      if (data.ai_config) {
        updateAiConfigDisplay(data.ai_config);
      }
    } catch (err) {
      // Server unreachable: after a few misses assume the backend is gone.
      if (++failures >= 3) goOffline();
    }
  }

  let failures = 0;
  let offlineShown = false;
  function goOffline() {
    if (!offlineShown) {
      offlineShown = true;
      document.body.className = 'state-offline';
      if (window.UltronCore) window.UltronCore.setState('offline');
      document.title = 'Ultron - Offline';
      if (coreStatusTextEl) coreStatusTextEl.textContent = 'Offline';
    }
    try { window.close(); } catch (e) { /* tab not script-closable; stays on Offline */ }
  }

  // One chip per service, and one line saying whether Ultron can work (textContent only).
  const GOOD_STATES = ['configured', 'active', 'authorized', 'polling'];
  function renderServices(data) {
    const s = data.services || {};
    const chips = [['ai', 'AI'], ['camera', 'Camera'], ['gmail', 'Gmail'], ['telegram', 'Telegram']].filter(([k]) => s[k]).map(([k, name]) => {
      const chip = document.createElement('span');
      chip.textContent = name;
      chip.className = GOOD_STATES.includes(s[k].state) ? 'on' : '';
      chip.title = `${name}: ${s[k].state.replace(/_/g, ' ')}`;
      return chip;
    });
    byId('svc-strip').replaceChildren(...chips);
    const problem = (data.health || []).find((i) => i.severity === 'error');
    const ready = !problem && s.ai && s.ai.state === 'configured';
    byId('ready-line').className = ready ? 'ready' : 'ready warn';
    setText('ready-line', ready ? '✔ All Systems Ready' : `⚠ ${problem ? problem.message : 'AI key missing'}`);
    byId('svc-strip').title = [problem && problem.message, s.camera && s.camera.error].filter(Boolean).join('\n');
  }

  // 3. Render State Accents & Subtitle
  function renderState(rawState) {
    const state = rawState.trim();
    const stateLower = state.toLowerCase();
    let normalized = 'idle';
    let subtitle = 'System Standby (Say "Ultron")';

    if (stateLower.includes('listen')) {
      normalized = 'listening';
      subtitle = 'Listening for commands...';
    } else if (stateLower.includes('think')) {
      normalized = 'thinking';
      subtitle = 'Analyzing & executing request...';
    } else if (stateLower.includes('speak')) {
      normalized = 'speaking';
      subtitle = 'Speaking response...';
    }

    document.body.className = `state-${normalized}`;
    if (window.UltronCore) window.UltronCore.setState(normalized);
    if (coreStatusTextEl && coreStatusTextEl.textContent !== subtitle) {
      coreStatusTextEl.textContent = subtitle;
    }
  }

  // 4. Render Live Hardware Stats. null = Windows has no such sensor: show "--", never a guess.
  const trend = { cpu: [], ram: [], net: [], temp: [] };
  function spark(name, value, max) {
    const h = trend[name];
    h.push(value);
    if (h.length > 60) h.shift();
    const top = max || Math.max(...h) * 1.15 || 1;
    const points = h.map((v, i) => `${(100 - (h.length - 1 - i) * 100 / 59).toFixed(1)},${(29 - 27 * Math.min(1, v / top)).toFixed(1)}`);
    byId(`${name}-spark`).setAttribute('d', `M${points.join('L')}`);
    byId(`${name}-area`).setAttribute('d', `M${points.join('L')}L100,30L${points[0].split(',')[0]},30Z`);
  }
  function gauge(name, percent, detail) {
    const known = typeof percent === 'number';
    const p = known ? Math.min(100, Math.max(0, percent)) : 0;
    byId(`${name}-ring`).style.strokeDasharray = `${p * 0.75} 100`;  // the dial spans 270 degrees
    setText(`${name}-value`, known ? `${Math.round(p)}%` : '--');
    setText(`${name}-detail`, detail);
  }
  const mbps = (v) => (typeof v === 'number' ? v.toFixed(1) : '--');

  function renderMetrics(m) {
    if (!m || m.cpu_percent === undefined) return;
    gauge('cpu', m.cpu_percent, m.cpu_freq_mhz ? `${(m.cpu_freq_mhz / 1000).toFixed(2)} GHz` : '--');
    gauge('gpu', m.gpu_percent, typeof m.gpu_percent === 'number' ? 'Load' : 'No sensor');
    gauge('ram', m.ram_percent, `${m.ram_used_gb} / ${Math.round(m.ram_total_gb)} GB`);
    gauge('disk', m.disk_percent, `${Math.round(m.disk_used_gb)} / ${Math.round(m.disk_total_gb)} GB`);
    for (const id of ['net-up', 'net-up-2']) setText(id, mbps(m.net_up_mbps));
    for (const id of ['net-down', 'net-down-2']) setText(id, mbps(m.net_down_mbps));
    setText('temp-value', typeof m.cpu_temp === 'number' ? `${Math.round(m.cpu_temp)}°C` : '--');
    setText('battery-value', `${m.battery_plugged ? '⚡' : '🔋'} ${m.battery_percent}%`);
    spark('cpu', m.cpu_percent, 100);
    spark('ram', m.ram_percent, 100);
    if (typeof m.net_down_mbps === 'number') spark('net', m.net_down_mbps + m.net_up_mbps);
    if (typeof m.cpu_temp === 'number') spark('temp', m.cpu_temp, 110);
  }

  // 5. Conversation: "live" is this session's feed; the other tabs read the saved archive.
  const searchEl = byId('chat-search');
  let range = 'live';
  let lastFeedSignature = null;

  function parseLog(entry) {
    const m = /^(user said|user|voice|telegram|ultron):\s*/i.exec(entry);
    if (!m) return { who: 'system', sender: '', text: entry };
    return { who: m[1].toLowerCase() === 'ultron' ? 'ultron' : 'user', sender: m[1], text: entry.slice(m[0].length) };
  }
  function renderFeed(rows, emptyText) {
    const signature = JSON.stringify([range, rows, emptyText]);
    if (signature === lastFeedSignature) return;
    lastFeedSignature = signature;
    if (!rows.length) rows = [{ who: 'system', sender: '', text: emptyText, time: '' }];
    chatMessagesEl.replaceChildren(...rows.map((r) => {
      const row = document.createElement('div');
      row.className = `msg-bubble ${r.who}`;
      const head = document.createElement('div');
      head.className = 'bubble-head';
      const sender = document.createElement('span');
      sender.className = 'bubble-sender';
      sender.textContent = r.who === 'system' ? 'System' : r.sender;
      const time = document.createElement('time');
      time.textContent = r.time || '';
      head.append(sender, time);
      const text = document.createElement('div');
      text.className = 'bubble-text';
      text.dir = 'auto';
      text.textContent = r.text;
      row.append(head, text);
      return row;
    }));
    chatMessagesEl.scrollTop = chatMessagesEl.scrollHeight;
  }
  // An approval card can shrink the feed: keep the newest message in view.
  new ResizeObserver(() => { chatMessagesEl.scrollTop = chatMessagesEl.scrollHeight; }).observe(chatMessagesEl);
  function renderLogs(logs, times) {
    currentLogs = logs;
    currentTimes = times;
    if (range !== 'live') return;
    const words = searchEl.value.toLowerCase().split(/\s+/).filter(Boolean);
    const rows = logs.map((entry, i) => ({ ...parseLog(entry.trim()), time: times[i] }))
      .filter((r) => r.text && words.every((w) => r.text.toLowerCase().includes(w)));
    renderFeed(rows, words.length ? 'No matching messages.' : 'Ultron is online. Listening for voice and commands.');
  }
  async function loadArchive() {
    const asked = range + searchEl.value;
    try {
      const resp = await api(`/history?range=${range}&q=${encodeURIComponent(searchEl.value)}`);
      const turns = resp.ok ? (await resp.json()).turns : [];
      if (asked !== range + searchEl.value) return;  // a newer tab or search replaced this one
      const today = new Date().toLocaleDateString('sv');  // YYYY-MM-DD, like the archive
      renderFeed(turns.reverse().map((t) => ({
        who: t.role === 'user' ? 'user' : 'ultron', sender: t.role === 'user' ? 'User' : 'Ultron', text: t.text,
        time: t.ts.startsWith(today) ? t.ts.slice(11, 16) : t.ts.slice(5, 16),
      })), 'No saved messages here.');
    } catch (err) {
      renderFeed([], 'Could not load the archive.');
    }
  }
  function refreshFeed() {
    if (range === 'live') renderLogs(currentLogs, currentTimes); else loadArchive();
  }
  function setRange(name) {
    range = name;
    document.querySelectorAll('#chat-range button').forEach((b) => b.setAttribute('aria-pressed', String(b.dataset.range === name)));
    refreshFeed();
  }
  byId('chat-range').addEventListener('click', (e) => { if (e.target.dataset.range) setRange(e.target.dataset.range); });
  let searchTimer = null;
  searchEl.addEventListener('input', () => { clearTimeout(searchTimer); searchTimer = setTimeout(refreshFeed, 250); });

  // 6. Interactive Command Submission via Text Input
  commandFormEl.addEventListener('submit', async function (e) {
    e.preventDefault();
    const cmd = commandInputEl.value.trim();
    if (!cmd) return;
    commandInputEl.value = '';
    searchEl.value = '';
    setRange('live');
    renderLogs(currentLogs.concat(`User: ${cmd}`), currentTimes.concat(shortTime()));  // shown before the server confirms
    renderState('Thinking');
    try {
      await sendCommand(cmd);
    } catch (err) {
      console.error('Command submission error:', err);
    }
  });
  byId('btn-clear-input').addEventListener('click', function () {
    commandInputEl.value = '';
    commandInputEl.focus();
  });

  // 7. Quick actions and modes
  byId('btn-clear-chat').addEventListener('click', async function () {
    try {
      await api('/clear_logs', 'POST');
      setRange('live');
      renderLogs([], []);
    } catch (err) {
      console.error('Clear logs error:', err);
    }
  });
  const lastFrom = (who) => (currentLogs.map(parseLog).filter((r) => r.who === who).pop() || {}).text;
  byId('btn-retry').addEventListener('click', function () {  // never re-sent by itself: the request may have had side effects
    commandInputEl.value = lastFrom('user') || '';
    commandInputEl.focus();
  });
  byId('btn-copy').addEventListener('click', async function () {
    const text = lastFrom('ultron');
    try {
      if (text) await navigator.clipboard.writeText(text);
      popToast(text ? 'Reply copied.' : 'There is no reply to copy yet.');
    } catch (err) {
      popToast('Could not copy the reply.');
    }
  });
  byId('btn-settings').addEventListener('click', () => openSettingsModal());
  byId('btn-hide').addEventListener('click', () => { if (window.pywebview) window.pywebview.api.dismiss(); });

  async function listenNow() {
    try {
      await api('/listen', 'POST', {});
      await fetchStatus();
      if (!/listen/i.test(lastStatus.state || '')) popToast('The microphone is muted or switched off.');
    } catch (err) {
      console.error('Listen error:', err);
    }
  }
  byId('btn-mic').addEventListener('click', listenNow);
  byId('btn-voice').addEventListener('click', listenNow);
  byId('btn-vision').addEventListener('click', () => {
    const camera = (lastStatus.services || {}).camera || {};
    sendCommand(camera.state === 'active' ? 'stop camera' : 'start camera').catch((err) => console.error('Camera error:', err));
  });

  // Tasks: what Ultron is doing now, then pending reminders and scheduled actions.
  let scheduled = [];
  let openList = '';
  const BUSY = { thinking: 'Thinking', executing_tool: 'Working', awaiting_approval: 'Waiting for your approval' };
  function fillTasks(el) {
    const rows = [];
    const busy = BUSY[lastStatus.phase];
    if (busy) rows.push(miniRow(lastFrom('user') ? `${busy}: ${lastFrom('user')}` : busy, null, 'busy'));
    scheduled.forEach((t) => {
      const side = document.createElement('span');
      side.className = 'mini-side';
      const cancel = document.createElement('button');
      cancel.type = 'button';
      cancel.className = 'icon-btn';
      cancel.textContent = '✕';
      cancel.title = 'Cancel this task';
      cancel.addEventListener('click', async () => { await api(`/scheduled/${t.id}`, 'DELETE'); loadScheduled(); });
      side.append(t.remaining, cancel);
      rows.push(miniRow(t.title, side));
    });
    el.replaceChildren(...(rows.length ? rows : [miniRow('Nothing running or scheduled', null, 'empty')]));
    return busy ? scheduled.length + 1 : scheduled.length;
  }
  let taskSignature = null;
  function renderTasks() {
    const signature = JSON.stringify([lastStatus.phase, scheduled, openList, lastFrom('user')]);
    if (signature === taskSignature) return;  // keeps the cancel buttons stable between polls
    taskSignature = signature;
    const count = fillTasks(byId('task-list'));
    byId('task-count').hidden = !count;
    setText('task-count', `${count} active`);
    if (openList === 'tasks') fillTasks(byId('list-body'));
  }
  async function loadScheduled() {
    try {
      const resp = await api('/scheduled');
      if (resp.ok) scheduled = (await resp.json()).tasks;
    } catch (err) { /* offline: keep the last list */ }
    renderTasks();
  }
  function showList(kind, title) {
    openList = kind;
    setText('list-title', title);
    byId('list-modal').style.display = 'flex';
    if (kind === 'tasks') { fillTasks(byId('list-body')); loadScheduled(); } else fillNotices(byId('list-body'));
  }
  byId('btn-automation').addEventListener('click', () => showList('tasks', 'AUTOMATION'));
  byId('btn-notifications').addEventListener('click', () => showList('notices', 'NOTIFICATIONS'));
  byId('btn-close-list').addEventListener('click', () => { openList = ''; byId('list-modal').style.display = 'none'; });

  // Microphone loudness for the waveform and meters; asked for only while the page is visible.
  setInterval(async function () {
    if (document.hidden || window.ultronHidden || offlineShown) return;
    try {
      const resp = await api('/level');
      const level = resp.ok ? (await resp.json()).level : 0;
      if (window.UltronCore) window.UltronCore.setLevel(level);
      document.documentElement.style.setProperty('--level', Math.min(1, Math.sqrt(level * 6)).toFixed(2));
    } catch (err) { /* fetchStatus reports the outage */ }
  }, 200);

  // 8. Export Chat as .txt File
  byId('btn-export-chat').addEventListener('click', function () {
    const logsToExport = currentLogs.length > 0 ? currentLogs : ['[SYSTEM] No conversation logs recorded.'];
    const timestamp = new Date().toISOString().replace(/[:.]/g, '-');
    const content = `U.L.T.R.O.N // Conversation Log Export\nExported: ${new Date().toLocaleString()}\n` +
      `============================================================\n\n` +
      logsToExport.join('\n\n') +
      `\n\n============================================================\n`;

    const blob = new Blob([content], { type: 'text/plain;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = `ultron_chat_${timestamp}.txt`;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    URL.revokeObjectURL(url);
  });

  // 9. AI Configuration Modal & Hot-Reloading
  const settingsModalEl = document.getElementById('settings-modal');
  const cardAiConfigEl = document.getElementById('card-ai-config');
  const btnCloseModalEl = document.getElementById('btn-close-modal');
  const btnCancelSettingsEl = document.getElementById('btn-cancel-settings');
  const settingsFormEl = document.getElementById('settings-form');
  const cfgModelEl = document.getElementById('cfg-model');
  const cfgApiKeyEl = document.getElementById('cfg-api-key');
  const cfgLanguageEl = document.getElementById('cfg-language');
  const cfgProviderEl = document.getElementById('cfg-provider');
  const cfgBaseUrlEl = document.getElementById('cfg-base-url');
  const cfgKeyGroupEl = document.getElementById('cfg-key-group');
  const cfgUrlGroupEl = document.getElementById('cfg-url-group');
  const cfgKeyLabelEl = document.getElementById('cfg-key-label');

  // Per-provider form hints. Saved values per provider come from /config -> cfg.providers.
  const PROVIDERS = {
    anthropic: { label: 'Anthropic', model: 'claude-sonnet-4-5', key: 'sk-ant-...', url: null },
    openai: { label: 'OpenAI', model: 'gpt-4o-mini', key: 'sk-...', url: null },
    gemini: { label: 'Gemini', model: 'gemini-2.5-flash', key: 'AIza...', url: null },
    ollama: { label: 'Ollama', model: 'qwen2.5-coder:3b', key: null, url: 'http://127.0.0.1:11434' },
    custom: { label: 'Custom', model: 'model-name', key: 'API key', url: 'https://api.groq.com/openai/v1 or https://openrouter.ai/api/v1' },
  };
  let cfgProviders = {};  // last /config summary: switching the dropdown shows each provider's saved values

  function renderProviderFields() {
    const meta = PROVIDERS[cfgProviderEl.value];
    const saved = cfgProviders[cfgProviderEl.value] || {};
    cfgModelEl.value = saved.model || '';
    cfgModelEl.placeholder = 'e.g. ' + meta.model;
    cfgKeyGroupEl.hidden = !meta.key;
    cfgKeyLabelEl.textContent = meta.label + ' API Key';
    cfgApiKeyEl.value = '';
    cfgApiKeyEl.placeholder = saved.has_api_key ? 'Key configured (leave blank to keep)' : (meta.key || '');
    cfgUrlGroupEl.hidden = !meta.url;
    cfgBaseUrlEl.value = saved.base_url || '';
    cfgBaseUrlEl.placeholder = meta.url || '';
  }
  if (cfgProviderEl) cfgProviderEl.addEventListener('change', renderProviderFields);

  function providerPayload() {
    const p = cfgProviderEl.value;
    return {
      provider: p,
      model: cfgModelEl.value.trim(),
      api_key: cfgApiKeyEl.value.trim(),
      base_url: PROVIDERS[p].url ? cfgBaseUrlEl.value.trim() : '',
    };
  }
  const btnSaveSettingsEl = document.getElementById('btn-save-settings');
  const btnTestSettingsEl = document.getElementById('btn-test-settings');
  const testStatusEl = document.getElementById('test-connection-status');
  const displayAiEngineEl = document.getElementById('display-ai-engine');
  const displayAiLangEl = document.getElementById('display-ai-lang');

  function updateAiConfigDisplay(cfg) {
    if (!cfg) return;
    if (displayAiEngineEl) {
      const label = (PROVIDERS[cfg.provider] || PROVIDERS.anthropic).label.toUpperCase();
      displayAiEngineEl.textContent = `${label} (${cfg.model || '-'})`;
      displayAiEngineEl.title = displayAiEngineEl.textContent;
      setText('model-name', cfg.model || '-');
    }
    if (displayAiLangEl && cfg.language) {
      displayAiLangEl.textContent = cfg.language;
    }
  }

  // Telegram / microphone / permissions / startup (token never comes back from the server).
  const sysEl = (id) => document.getElementById(id);
  async function sjson(path, body) {
    const opts = { headers: { 'Content-Type': 'application/json', 'X-HUD-Token': HUD_TOKEN } };
    if (body !== undefined) { opts.method = 'POST'; opts.body = JSON.stringify(body); }
    const resp = await fetch(path, opts);
    const data = await resp.json().catch(() => ({}));
    if (resp.status === 428 && body !== undefined && !body.pin) {  // R-3: PIN-protected change
      const pin = window.prompt('Enter your approval PIN to confirm this change');
      if (pin) return sjson(path, { ...body, pin: pin });
    }
    if (!resp.ok) throw new Error(data.error || 'Request failed');
    return data;
  }
  function note(id, text, ok) {
    const el = sysEl(id);
    if (el) { el.textContent = text; el.className = 'pin-feedback ' + (ok ? 'ok' : 'err'); }
  }
  function renderTelegram(tg) {
    sysEl('tg-badge').hidden = !tg.token_saved;
    sysEl('tg-token').value = '';
    sysEl('tg-token').placeholder = tg.token_saved ? 'Token saved (leave blank to keep)' : 'Bot Token (123456789:AA...)';
    sysEl('tg-chat').value = tg.chat_id || '';
    const state = tg.warning ? tg.warning : tg.state === 'polling' ? 'Connected: listening for commands' : (tg.token_saved ? 'Saved, connecting...' : 'Not connected');
    note('tg-feedback', state, !tg.warning && tg.state === 'polling');
  }
  async function tgAction(action) {
    const body = { action: action, bot_token: sysEl('tg-token').value.trim(), chat_id: sysEl('tg-chat').value.trim() };
    note('tg-feedback', action === 'test' ? 'Testing...' : 'Working...', true);
    try {
      const data = await sjson('/settings/telegram', body);
      if (action === 'test') { note('tg-feedback', data.message, data.ok); return; }
      renderTelegram(data.telegram);
      if (action === 'save') setTimeout(() => sjson('/settings').then((s) => renderTelegram(s.telegram)).catch(() => {}), 3000);
    } catch (err) { note('tg-feedback', err.message, false); }
  }
  async function loadSystemSettings() {
    try {
      const s = await sjson('/settings');
      renderTelegram(s.telegram);
      Object.entries(s.permissions).forEach(([k, v]) => { sysEl('perm-' + k).checked = v; });
      note('perm-feedback', s.permissions_error || '', false);
      const st = sysEl('startup-toggle');
      st.checked = s.startup.enabled;
      st.disabled = !s.startup.supported;
    } catch (err) { note('perm-feedback', err.message, false); }
    try {
      const m = await sjson('/settings/microphones');
      const sel = sysEl('mic-device');
      sel.textContent = '';
      const add = (value, label) => { const o = document.createElement('option'); o.value = value; o.textContent = label; sel.appendChild(o); };
      add('', 'System default' + (m.active && m.active.name && !m.saved ? ' (active: ' + m.active.name + ')' : ''));
      m.devices.forEach((d) => add(d.name, d.name + (d.default ? ' [default]' : '') + (m.active && m.active.index === d.index ? ' [active]' : '')));
      sel.value = m.saved_available ? (m.saved || '') : '';
      note('mic-feedback', m.saved && !m.saved_available ? 'Saved microphone "' + m.saved + '" not found: using the system default.' : '', false);
    } catch (err) { note('mic-feedback', err.message, false); }
  }
  sysEl('btn-tg-toggle').addEventListener('click', () => {
    const t = sysEl('tg-token'), show = t.type === 'password';
    t.type = show ? 'text' : 'password';
    sysEl('btn-tg-toggle').textContent = show ? 'HIDE' : 'SHOW';
  });
  sysEl('btn-tg-save').addEventListener('click', () => tgAction('save'));
  sysEl('btn-tg-test').addEventListener('click', () => tgAction('test'));
  sysEl('btn-tg-clear').addEventListener('click', () => tgAction('disconnect'));
  sysEl('btn-mic-save').addEventListener('click', async () => {
    try {
      await sjson('/settings/microphone', { device: sysEl('mic-device').value });
      note('mic-feedback', 'Saved: the microphone restarts in a moment', true);
    } catch (err) { note('mic-feedback', err.message, false); }
  });
  document.querySelectorAll('[data-perm]').forEach((box) => box.addEventListener('change', async () => {
    try {
      const r = await sjson('/settings/permissions', { [box.dataset.perm]: box.checked });
      note('perm-feedback', 'Saved', true);
      Object.entries(r.permissions).forEach(([k, v]) => { sysEl('perm-' + k).checked = v; });
    } catch (err) { box.checked = !box.checked; note('perm-feedback', err.message, false); }
  }));
  sysEl('startup-toggle').addEventListener('change', async (ev) => {
    try {
      const r = await sjson('/settings/startup', { enabled: ev.target.checked });
      ev.target.checked = r.enabled;
      note('perm-feedback', r.enabled ? 'Ultron will start with Windows' : 'Start with Windows is off', true);
    } catch (err) { ev.target.checked = !ev.target.checked; note('perm-feedback', err.message, false); }
  });

  async function openSettingsModal() {
    if (!settingsModalEl) return;
    settingsModalEl.style.display = 'flex';
    if (testStatusEl) {
      testStatusEl.style.display = 'none';
      testStatusEl.textContent = '';
    }

    try {
      const resp = await fetch('/config?t=' + Date.now(), { headers: { 'X-HUD-Token': HUD_TOKEN } });
      if (resp.ok) {
        const cfg = await resp.json();
        cfgProviders = cfg.providers || {};
        cfgProviderEl.value = PROVIDERS[cfg.provider] ? cfg.provider : 'anthropic';
        renderProviderFields();
        if (cfgLanguageEl) cfgLanguageEl.value = cfg.language || 'English';
        renderPinState(!!cfg.pin_enabled);
        pinFeedback('', true);
      }
    } catch (err) {
      console.error('Failed to load settings:', err);
    }
    loadSystemSettings();
  }

  // Approval PIN management (/config/pin). Raw PINs live only in the inputs and the request body.
  const pinEl = (id) => document.getElementById(id);
  const PIN_MSG = {
    saved: 'PIN saved',
    changed: 'PIN changed',
    disabled: 'PIN disabled',
    mismatch: 'PINs do not match',
    format: 'PIN must be 4-12 characters',
    wrong: 'Wrong current PIN',
    locked: 'Too many attempts, wait a minute',
    failed: 'Could not save',
  };

  function renderPinState(enabled) {
    const set = pinEl('pin-set-block'), active = pinEl('pin-active-block'), badge = pinEl('pin-badge');
    if (!set || !active || !badge) return;
    set.hidden = enabled;
    active.hidden = !enabled;
    badge.hidden = !enabled;
    ['pin-new-set', 'pin-confirm-set', 'pin-current', 'pin-new'].forEach((id) => { pinEl(id).value = ''; });
  }

  function pinFeedback(text, ok) {
    const el = pinEl('pin-feedback');
    if (!el) return;
    el.textContent = text;
    el.className = 'pin-feedback ' + (ok ? 'ok' : 'err');
  }

  async function pinRequest(action, currentPin, newPin, okMsg) {
    try {
      const resp = await fetch('/config/pin', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-HUD-Token': HUD_TOKEN },
        body: JSON.stringify({ action: action, current_pin: currentPin, new_pin: newPin }),
      });
      if (resp.ok) {
        const data = await resp.json();
        renderPinState(!!data.pin_enabled);
        pinFeedback(okMsg, true);
      } else {
        pinFeedback(resp.status === 403 ? PIN_MSG.wrong : resp.status === 429 ? PIN_MSG.locked
          : resp.status === 400 ? PIN_MSG.format : PIN_MSG.failed, false);
      }
    } catch (err) {
      pinFeedback(PIN_MSG.failed, false);
    }
  }

  if (pinEl('btn-pin-save')) {
    pinEl('btn-pin-save').addEventListener('click', () => {
      const pin = pinEl('pin-new-set').value;
      if (pin !== pinEl('pin-confirm-set').value) return pinFeedback(PIN_MSG.mismatch, false);
      pinRequest('set', '', pin, PIN_MSG.saved);
    });
    pinEl('btn-pin-change').addEventListener('click', () =>
      pinRequest('change', pinEl('pin-current').value, pinEl('pin-new').value, PIN_MSG.changed));
    pinEl('btn-pin-disable').addEventListener('click', () =>
      pinRequest('disable', pinEl('pin-current').value, '', PIN_MSG.disabled));
  }

  function closeSettingsModal() {
    if (settingsModalEl) {
      settingsModalEl.style.display = 'none';
    }
  }

  if (cardAiConfigEl) {
    cardAiConfigEl.addEventListener('click', openSettingsModal);
  }
  if (btnCloseModalEl) {
    btnCloseModalEl.addEventListener('click', closeSettingsModal);
  }
  if (btnCancelSettingsEl) {
    btnCancelSettingsEl.addEventListener('click', closeSettingsModal);
  }

  // Handle saving configuration
  if (settingsFormEl) {
    settingsFormEl.addEventListener('submit', async function (e) {
      e.preventDefault();

      const payload = { ...providerPayload(), language: cfgLanguageEl ? cfgLanguageEl.value : 'English' };

      const origBtnText = btnSaveSettingsEl ? btnSaveSettingsEl.textContent : 'SAVE & APPLY';
      if (btnSaveSettingsEl) {
        btnSaveSettingsEl.textContent = 'SAVING...';
        btnSaveSettingsEl.disabled = true;
      }

      try {
        {  // sjson prompts for the approval PIN on 428 (A-9) and throws on any other failure
          const updated = await sjson('/config', payload);
          updateAiConfigDisplay(updated);
          if (btnSaveSettingsEl) btnSaveSettingsEl.textContent = 'SAVED ✓';
          setTimeout(() => {
            closeSettingsModal();
            if (btnSaveSettingsEl) {
              btnSaveSettingsEl.textContent = origBtnText;
              btnSaveSettingsEl.disabled = false;
            }
          }, 500);
        }
      } catch (err) {
        console.error('Save settings error:', err);
        if (btnSaveSettingsEl) {
          btnSaveSettingsEl.textContent = 'ERROR ✗';
          setTimeout(() => {
            btnSaveSettingsEl.textContent = origBtnText;
            btnSaveSettingsEl.disabled = false;
          }, 1500);
        }
      }
    });
  }

  // Handle Test Connection Button
  if (btnTestSettingsEl) {
    btnTestSettingsEl.addEventListener('click', async function () {
      const payload = providerPayload();

      if (testStatusEl) {
        testStatusEl.className = 'test-status loading';
        testStatusEl.textContent = 'Testing connection...';
        testStatusEl.style.display = 'flex';
      }

      btnTestSettingsEl.disabled = true;
      btnTestSettingsEl.textContent = 'TESTING...';

      try {
        const data = await sjson('/test_config', payload);
        if (testStatusEl) {
          if (data.ok) {
            testStatusEl.className = 'test-status success';
            testStatusEl.textContent = `✓ ${data.message || 'Connected successfully!'}`;
          } else {
            testStatusEl.className = 'test-status error';
            testStatusEl.textContent = `✗ Error: ${data.message || 'Connection failed'}`;
          }
        }
      } catch (err) {
        if (testStatusEl) {
          testStatusEl.className = 'test-status error';
          testStatusEl.textContent = `✗ Error: ${err.message || 'Network request failed'}`;
        }
      } finally {
        btnTestSettingsEl.disabled = false;
        btnTestSettingsEl.textContent = 'TEST CONNECTION';
      }
    });
  }

  // 10. Pending Tool Approvals Panel
  // Request data comes from tool args (model/user controlled): render with textContent only.
  const approvalsCardEl = document.getElementById('approvals-card');
  const approvalsListEl = document.getElementById('approvals-list');
  let lastApprovalsSignature = null;  // null = redraw; '' already means "no approvals"
  const approvalsInFlight = new Set();

  function renderApprovals(pending) {
    if (!approvalsCardEl || !approvalsListEl) return;
    const signature = pending.map((p) => `${p.id}:${p.expires_in}:${p.pin_required}:${p.attempts_left}`).join('|');
    if (signature === lastApprovalsSignature) return;
    lastApprovalsSignature = signature;

    approvalsCardEl.hidden = pending.length === 0;
    // The list is rebuilt every second: keep a half-typed PIN and its focus.
    const savedPins = {};
    approvalsListEl.querySelectorAll('input[data-req]').forEach((el) => {
      savedPins[el.dataset.req] = { value: el.value, focused: document.activeElement === el };
    });
    approvalsListEl.replaceChildren();

    pending.forEach((req) => {
      const item = document.createElement('div');
      item.className = 'approval-item';

      const title = document.createElement('div');
      title.className = 'approval-tool';
      title.textContent = `${req.tool} — via ${req.channel}${req.tainted ? ' ⚠ untrusted web/email content involved · محتوى غير موثوق' : ''}`;

      const summary = document.createElement('div');
      summary.className = 'approval-summary';
      summary.textContent = req.summary; summary.style.whiteSpace = 'pre-wrap';

      const args = document.createElement('details');
      args.className = 'approval-details';
      const argsSummary = document.createElement('summary');
      argsSummary.textContent = 'Show technical details';
      const argsPre = document.createElement('pre');
      argsPre.className = 'approval-args';
      argsPre.textContent = req.args_preview;
      args.append(argsSummary, argsPre);

      const footer = document.createElement('div');
      footer.className = 'approval-actions';
      const timer = document.createElement('span');
      timer.className = 'approval-timer';
      timer.textContent = `expires in ${req.expires_in}s`;

      const busy = approvalsInFlight.has(req.id);
      const denyBtn = document.createElement('button');
      denyBtn.type = 'button';
      denyBtn.className = 'header-btn deny-btn';
      denyBtn.disabled = busy;
      denyBtn.addEventListener('click', () => submitApproval(req, 'deny'));

      if (req.pin_required) {
        // PIN mode: a correct PIN executes immediately; there is no Approve button.
        denyBtn.textContent = 'Cancel';
        const pinInput = document.createElement('input');
        pinInput.type = 'password';
        pinInput.className = 'form-control pin-input';
        pinInput.placeholder = 'PIN · الرمز';
        pinInput.maxLength = 12;
        pinInput.autocomplete = 'off';
        pinInput.dataset.req = req.id;
        pinInput.disabled = busy;
        const saved = savedPins[req.id];
        if (saved) pinInput.value = saved.value;
        pinInput.addEventListener('keydown', (e) => {
          if (e.key === 'Enter') { e.preventDefault(); submitPin(req, pinInput); }
        });
        footer.append(timer, pinInput, denyBtn);
        item.append(title, summary, args);
        if (req.attempts_left < 3) {
          const err = document.createElement('div');
          err.className = 'pin-error';
          err.textContent = `Wrong PIN — ${req.attempts_left} attempt(s) left · رمز خاطئ، المحاولات المتبقية: ${req.attempts_left}`;
          item.append(err);
        }
        item.append(footer);
        approvalsListEl.appendChild(item);
        // Focus a new card's input (or restore the focus it had before the rebuild).
        if (!busy && (!saved || saved.focused)) pinInput.focus();
        return;
      }

      const approveBtn = document.createElement('button');
      approveBtn.type = 'button';
      approveBtn.className = 'header-btn approve-btn';
      approveBtn.textContent = 'Approve';
      approveBtn.disabled = busy;
      denyBtn.textContent = 'Deny';
      approveBtn.addEventListener('click', () => submitApproval(req, 'approve'));

      footer.append(timer, approveBtn, denyBtn);
      item.append(title, summary, args, footer);
      approvalsListEl.appendChild(item);
    });
  }

  async function fetchApprovals() {
    try {
      const resp = await fetch('/approvals?t=' + Date.now(), {
        cache: 'no-store',
        headers: { Accept: 'application/json', 'X-HUD-Token': HUD_TOKEN },
      });
      if (!resp.ok) return;
      const data = await resp.json();
      renderApprovals(Array.isArray(data.pending) ? data.pending : []);
    } catch (err) {
      // Offline / reconnecting
    }
  }

  async function submitPin(req, input) {
    const pin = input.value;
    if (!pin || approvalsInFlight.has(req.id)) return;
    input.value = '';  // never keep the PIN in the DOM after submitting
    approvalsInFlight.add(req.id);
    lastApprovalsSignature = null;
    try {
      await fetch('/approve', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-HUD-Token': HUD_TOKEN },
        body: JSON.stringify({ id: req.id, pin: pin }),
      });
    } catch (err) {
      console.error('PIN submission error');
    } finally {
      approvalsInFlight.delete(req.id);
      lastApprovalsSignature = null;
      fetchApprovals();
    }
  }

  async function submitApproval(req, decision) {
    if (approvalsInFlight.has(req.id)) return;
    approvalsInFlight.add(req.id);
    lastApprovalsSignature = null;
    try {
      // args_hash binds the decision to exactly the args shown above.
      await fetch('/approve', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-HUD-Token': HUD_TOKEN },
        body: JSON.stringify({ id: req.id, decision: decision, args_hash: req.args_hash }),
      });
    } catch (err) {
      console.error('Approval submission error:', err);
    } finally {
      approvalsInFlight.delete(req.id);
      lastApprovalsSignature = null;
      fetchApprovals();
    }
  }

  // Wi-Fi password the user asked to see: popped once from /reveal, shown 30 s, textContent only.
  const revealCardEl = document.getElementById('reveal-card');
  let revealTimer = null;
  setInterval(async function () {
    if (!revealCardEl) return;
    try {
      const resp = await fetch('/reveal', { method: 'POST', cache: 'no-store',
        headers: { 'X-HUD-Token': HUD_TOKEN, 'Content-Type': 'application/json' }, body: '{}' });
      const data = resp.ok ? await resp.json() : null;
      if (!data || !data.reveal) return;
      document.getElementById('reveal-label').textContent = data.reveal.label;
      document.getElementById('reveal-secret').textContent = data.reveal.secret;
      revealCardEl.hidden = false;
      clearTimeout(revealTimer);
      revealTimer = setTimeout(function () {
        revealCardEl.hidden = true;
        document.getElementById('reveal-secret').textContent = '';
      }, 30000);
    } catch (err) {
      console.error('Reveal poll error:', err);
    }
  }, 1500);

  // 10. Memories modal: what Ultron has saved, one tab per store. Text is always set via textContent.
  const memListEl = byId('memories-list');
  const MEM_EMPTY = { memories: 'No saved facts or preferences.', profile: 'The profile is empty.', habits: 'No habits recorded.',
    routines: 'No saved routines. Ask Ultron to save one.', recipes: 'No saved recipes. After a task, say "save that as" and a name.' };
  const STEP_LABEL = { open_app: 'App', open_folder: 'Folder', open_url: 'Link' };
  let memTab = 'memories';
  let memData = {};

  function memNote(text) { byId('memory-note').hidden = !text; setText('memory-note', text); }
  async function memSend(path, body) {
    let status = 0;
    let error = 'Ultron did not answer. Try again.';
    try {
      const resp = await api(path, 'POST', body);
      status = resp.status;
      error = resp.ok ? '' : (await resp.json()).error;
    } catch (err) { /* offline: the message above */ }
    if (status === 200 || status === 404) await loadMemories();  // after any other error the typed text stays
    memNote(error);
    return !error;
  }
  function memButton(label, title, onClick) {
    const button = document.createElement('button');
    button.type = 'button'; button.className = 'header-btn';
    button.textContent = label; button.title = title; button.setAttribute('aria-label', title);
    button.addEventListener('click', onClick);
    return button;
  }
  // item: what the server needs to find it. max: length limit when it can be edited, 0 when not.
  function memRow(item, text, meta, max, canDelete) {
    const row = document.createElement('div');
    row.className = 'memory-row' + (item.store === 'step' ? ' step' : '');
    const main = document.createElement('div');
    const label = document.createElement('div');
    label.className = 'memory-text'; label.dir = 'auto'; label.textContent = text;
    const info = document.createElement('div');
    info.className = 'memory-meta'; info.textContent = meta;
    main.append(label, info);
    row.append(main);
    const send = async (change) => {
      row.inert = true;  // one request at a time
      const saved = await memSend('/memories/change', { ...item, old: text, ...change });
      row.inert = false;
      return saved;
    };
    if (max) row.append(memButton('✎', 'Edit', () => {
      const input = document.createElement('input');
      input.type = 'text'; input.className = 'form-control'; input.dir = 'auto'; input.maxLength = max; input.value = text;
      input.setAttribute('aria-label', 'New text');
      const save = async () => { if (!(await send({ action: 'edit', text: input.value }))) input.focus(); };
      input.addEventListener('keydown', (e) => {
        if (e.key === 'Enter' && !e.isComposing) save();
        if (e.key === 'Escape') { e.stopPropagation(); renderMemories(); }  // the popup itself closes on Escape
      });
      row.replaceChildren(input, memButton('Save', 'Save', save), memButton('Cancel', 'Cancel', renderMemories));
      input.focus();
    }));
    if (canDelete) {
      let armed = 0;
      const del = memButton('✕', 'Delete', (e) => {
        if (armed) { if (e.detail < 2) { clearTimeout(armed); send({ action: 'delete' }); } return; }  // a double-click is not two decisions
        const show = (face, name) => { del.textContent = face; del.setAttribute('aria-label', name); };
        show('Delete?', 'Click again to delete');
        armed = setTimeout(() => { armed = 0; show('✕', 'Delete'); }, 4000);
      });
      row.append(del);
    }
    return row;
  }
  const MEM_ROWS = {
    memories: (list) => [...list].sort((a, b) => (a.kind === 'outcome') - (b.kind === 'outcome')).map((m) => memRow(
      { store: 'memory', id: m.id }, m.text,
      `${m.kind === 'outcome' ? 'task log' : m.kind} · ${m.source} · ${new Date(m.created * 1000).toLocaleString('sv').slice(0, 16)}`,
      m.kind === 'outcome' ? 0 : 500, true)),
    profile: (list) => list.map((line) => memRow({ store: 'profile' }, line, '', 1500, true)),
    habits: (list) => list.map((h) => memRow({ store: 'habit' }, h.habit, `${h.kind} · ${h.count}× · last ${h.last}`, 200, true)),
    routines: (list) => list.flatMap((r) => [
      memRow({ store: 'routine' }, r.name, `${r.steps.length} step(s)`, 40, true),
      ...r.steps.map((s, i) => memRow({ store: 'step', routine: r.name, id: i }, s.value, STEP_LABEL[s.type], 500, false))]),
    recipes: (list) => list.flatMap((r) => [  // the steps can only be read: they are what was approved
      memRow({ store: 'recipe' }, r.name, `${r.steps.length} step(s)`, 0, true),
      ...r.steps.map((s, i) => memRow({ store: 'step' }, s.value, `Step ${i + 1}`, 0, false))]),
  };
  function renderMemories() {
    const data = memData[memTab];
    const rows = data ? MEM_ROWS[memTab](data) : [];
    memListEl.replaceChildren(...(rows.length ? rows : [miniRow(data ? MEM_EMPTY[memTab] : 'This list could not be read. Try again in a moment.', null, 'empty')]));
    byId('memory-add').hidden = memTab !== 'memories';
    document.querySelectorAll('#memory-tabs button').forEach((b) => b.setAttribute('aria-pressed', String(b.dataset.tab === memTab)));
    memNote('');
  }
  async function loadMemories() {
    try {
      const resp = await api('/memories');
      memData = resp.ok ? await resp.json() : {};
    } catch (err) { memData = {}; }
    renderMemories();
  }
  byId('btn-memories').addEventListener('click', () => { byId('memories-modal').style.display = 'flex'; loadMemories(); });
  byId('btn-close-memories').addEventListener('click', () => { byId('memories-modal').style.display = 'none'; });
  byId('memory-tabs').addEventListener('click', (e) => { if (e.target.dataset.tab) { memTab = e.target.dataset.tab; loadMemories(); } });
  byId('btn-memory-add').addEventListener('click', async () => {
    const textEl = byId('memory-text');
    if (textEl.value.trim() && await memSend('/memories', { kind: byId('memory-kind').value, text: textEl.value.trim() })) textEl.value = '';
  });

  // Phone Remote (QR): the QR is an inline SVG data URI built locally (works offline on the LAN).
  const remoteModalEl = document.getElementById('remote-modal');
  const btnRemoteEl = document.getElementById('btn-remote-qr');
  if (btnRemoteEl && remoteModalEl) {
    btnRemoteEl.addEventListener('click', async function () {
      const body = document.getElementById('remote-body');
      body.textContent = 'Loading…';
      remoteModalEl.style.display = 'flex';
      try {
        const d = await (await fetch('/remote_qr', { headers: { 'X-HUD-Token': HUD_TOKEN } })).json();
        body.textContent = '';
        if (!d.enabled) { body.textContent = 'Phone remote is off. Set ALTRON_REMOTE_ENABLED=true in .env and restart Ultron.'; return; }
        const img = document.createElement('img');
        img.src = d.qr; img.alt = 'QR code'; img.style.cssText = 'width:240px;background:#fff;border-radius:6px';
        const cap = document.createElement('div');
        cap.textContent = 'Scan on the same Wi-Fi. Anyone with this code can send commands until Ultron restarts.';
        body.append(img, cap);
      } catch (err) { body.textContent = 'Could not load the QR code.'; }
    });
    document.getElementById('btn-close-remote').addEventListener('click', function () { remoteModalEl.style.display = 'none'; });
  }

  // Initial fetch and 1-second interval polling
  fetchStatus();
  fetchApprovals();
  loadScheduled();
  renderNotices();
  setInterval(fetchStatus, 1000);
  setInterval(loadScheduled, 10000);
  setInterval(fetchApprovals, 1000);
})();
