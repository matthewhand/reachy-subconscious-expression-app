// A single state stream per visible document. Only explicit events issue writes.
(() => {
  'use strict';
  const byId = id => document.getElementById(id);
  const notice = byId('notice');
  let hideNotice;
  function notify(message, kind = 'success') {
    clearTimeout(hideNotice);
    notice.hidden = false;
    notice.dataset.kind = kind;
    notice.textContent = message;
    hideNotice = setTimeout(() => { notice.hidden = true; }, kind === 'error' ? 12000 : 5400);
  }

  const toggle = byId('theme-toggle');
  const root = document.documentElement;
  function themeLabel() {
    const next = root.dataset.theme === 'light' ? 'dark' : 'light';
    toggle.title = 'Use ' + next + ' theme';
    toggle.setAttribute('aria-label', toggle.title);
  }
  themeLabel();
  toggle.addEventListener('click', () => {
    root.dataset.theme = root.dataset.theme === 'light' ? 'dark' : 'light';
    try { localStorage.setItem('reachy.split.theme', root.dataset.theme); } catch { /* optional */ }
    themeLabel();
  });

  // Rely on the existing HttpOnly same-origin cookie. Never move the token
  // to local storage, markup, websocket URLs or navigation links.
  async function request(method, path, body, form = false) {
    const url = new URL(path, location.origin);
    if (url.origin !== location.origin || !path.startsWith('/')) throw Error('Invalid destination');
    const control = new AbortController();
    const timeout = setTimeout(() => control.abort(), 7000);
    const options = { method, mode: 'same-origin', cache: 'no-store', credentials: 'same-origin',
                      signal: control.signal, redirect: 'error' };
    if (body != null) {
      options.body = form ? new URLSearchParams(body) : JSON.stringify(body);
      if (!form) options.headers = { 'Content-Type': 'application/json' };
    }
    try {
      const response = await fetch(url, options);
      const data = response.status === 204 ? {} : await response.json().catch(() => null);
      if (!response.ok || data == null || data.ok === false) {
        const message = ({
          401: 'Sign in again to continue.',
          403: 'This action requires additional permissions.',
          409: 'This change conflicts with the current settings or processing scope.',
          422: 'Check your choices and try again.',
          429: 'Please wait before trying again.'
        })[response.status] || 'Request not confirmed. Check the current state.';
        throw Object.assign(Error(message), {status: response.status});
      }
      return data;
    } catch (err) {
      if (err.status) throw err;
      throw Error(method === 'GET' ? 'Unable to read Reachy.' : 'Request unconfirmed. Check Reachy before retrying.');
    } finally {
      clearTimeout(timeout);
    }
  }
  const get = path => request('GET', path);
  const post = (path, data) => request('POST', path, data, true);
  const json = (method, path, data) => request(method, path, data);

  const listeners = new Set();
  const status = byId('connection');
  const hangup = byId('hangup');
  const estop = byId('estop');
  const inCall = s => s.online && !s.guardian.guard_mode_engaged &&
    s.guardian.state !== 'SLEEPING' && (s.conscious?.alive === true ||
      ['LISTENING', 'SPEAKING', 'THINKING', 'MUTED', 'CONVERSING'].includes(s.guardian.state));
  let current, socket, stale, reconnect, refreshing;
  let generation = 0, revision = 0, retryMs = 1000, running = false;
  function publish(raw) {
    const header = raw.header || {};
    const guardian = raw.guardian || {};
    const online = guardian.online === true;
    const s = { ...raw, ...header, guardian, online };
    // The compatibility /state response lacks route details. A manual refresh
    // can retain the fresh socket projection only until its watchdog expires.
    const voice = raw.voice_route || {};
    const live = inCall(s) && !guardian.motor_estop && !!voice.active;
    s.route = {
      active: live ? voice.active : null,
      preferred: voice.preferred || null,
      reason: online ? voice.reason || null : null,
      scope: s.processing_scope || null,
      latency_ms: live && Number.isFinite(voice.latency_ms) ? voice.latency_ms : null
    };
    current = s;
    revision++;
    status.dataset.status = online ? 'online' : 'offline';
    const latched = online && guardian.motor_estop === true;
    const label = latched ? 'E-stopped' : online ? 'Online' : 'Offline';
    if (status.textContent !== label) status.textContent = label;
    hangup.disabled = !inCall(s) || hangup.hasAttribute('aria-busy');
    for (const render of listeners) render(s);
  }

  // A slow GET must never overwrite a more recent socket frame. Failed reads
  // cannot leave stale controls armed. No POST is replayed on reconnection.
  function refresh() {
    if (refreshing) return refreshing;
    const session = generation, before = revision;
    const job = get('/state').then(data => {
      if (running && session === generation && before === revision) {
        if (data && current?.voice_route && inCall(current) &&
            data.guardian?.online && data.guardian.state === current.guardian.state &&
            data.conscious?.session_id === current.conscious?.session_id) {
          data.voice_route = current.voice_route;
        }
        publish(data || {});
      }
    }, () => {
      if (running && session === generation && before === revision) publish({});
    }).finally(() => {
      if (refreshing === job) refreshing = null;
    });
    refreshing = job;
    return job;
  }
  function disconnect() {
    clearTimeout(stale);
    clearTimeout(reconnect);
    const old = socket;
    socket = null;
    if (old) old.close();
  }
  function retry() {
    disconnect();
    if (!running) return;
    publish({});
    reconnect = setTimeout(() => { refresh(); connect(); }, retryMs);
    retryMs = Math.min(12000, retryMs * 2);
  }
  function connect() {
    const protocol = location.protocol === 'https:' ? 'wss://' : 'ws://';
    try {
      socket = new WebSocket(protocol + location.host + '/ws/state?view=split');
    } catch {
      retry();
      return;
    }
    const ws = socket;
    stale = setTimeout(retry, 5000);
    ws.onmessage = event => {
      if (ws !== socket) return;
      let data;
      try { data = JSON.parse(event.data); } catch { retry(); return; }
      if (!data || typeof data !== 'object') { retry(); return; }
      clearTimeout(stale);
      stale = setTimeout(retry, 5000);
      retryMs = 1000;
      publish(data);
    };
    ws.onclose = () => { if (ws === socket) retry(); };
  }
  function visible(shouldRun) {
    if (shouldRun === running) return;
    running = shouldRun;
    generation++;
    refreshing = null;
    if (running) {
      refresh();
      connect();
    } else {
      disconnect();
      publish({});
    }
  }

  async function stop(button, path, verb, label) {
    if (button.disabled) return;
    button.disabled = true;
    button.setAttribute('aria-busy', 'true');
    try {
      const receipt = await post(path);
      if (receipt.ok !== true || receipt.verb !== verb) throw Error('Unexpected stop receipt');
      notify(label + ' requested. Check Reachy for confirmation.');
      refresh();
    } catch {
      notify(label + ' unconfirmed. Check Reachy directly.', 'error');
    } finally {
      button.removeAttribute('aria-busy');
      button.disabled = button === hangup && !inCall(current);
    }
  }
  hangup.disabled = true;
  hangup.addEventListener('click', () => stop(hangup, '/control/terminate_conversation', 'terminate_conv', 'Hang-up'));
  estop.addEventListener('click', () => stop(estop, '/control/terminate_motors', 'kill_motors', 'E-stop'));
  window.Reachy = Object.freeze({
    section: document.body.dataset.section, get, post, json, refresh, notify,
    subscribe(render) {
      listeners.add(render);
      if (current) render(current);
      return () => listeners.delete(render);
    }
  });
  document.addEventListener('visibilitychange', () => visible(!document.hidden));
  window.addEventListener('pagehide', () => visible(false));
  window.addEventListener('pageshow', () => visible(!document.hidden));
  visible(!document.hidden);
})();
