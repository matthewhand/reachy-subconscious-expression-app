// Read-only operations. Keep transcript text, endpoints, credentials and raw errors out of the DOM.
(() => {
  'use strict';
  const R = window.Reachy;
  const root = document.querySelector('.ops');
  const find = selector => root.querySelector(selector);
  const pick = (labels, key) => typeof key === 'string' && Object.hasOwn(labels, key) ? labels[key] : null;
  const toggle = (v, yes = 'On', no = 'Off') => v === true ? yes : v === false ? no : null;
  const value = (n, unit = '') => Number.isFinite(n) && n >= 0 ? n + unit : null;
  const clock = ts => {
    const d = new Date(ts * 1000);
    return Number.isFinite(ts) && !isNaN(d) ? d.toTimeString().slice(0, 8) : null;
  };
  function node(tag, text, style) {
    const el = document.createElement(tag);
    if (text) el.textContent = text;
    if (style) el.className = style;
    return el;
  }
  function reading(key, text, tone = '') {
    const el = find('[data-reading="' + key + '"]');
    if (!el) return;
    el.textContent = text ?? 'Unknown';
    el.dataset.tone = text == null ? 'quiet' : tone;
  }

  find('#ops-section').addEventListener('change', event => location.assign(event.target.value));
  root.dataset.ready = 'true';
  const states = {SLEEPING: 'Sleeping', LISTENING: 'Listening', THINKING: 'Thinking',
    SPEAKING: 'Speaking', IDLE: 'Idle', MUTED: 'Muted', CONVERSING: 'In conversation'};
  R.subscribe(s => {
    const g = s.online ? s.guardian : {};
    const route = s.route;
    const active = s.online ? route.active : null;
    const state = pick(states, g.state);
    reading('guardian', state, 'live');
    reading('wake', g.motor_estop || g.sleep_locked ? 'Paused' : toggle(g.wake_word_armed, 'Armed', 'Disarmed'));
    reading('quiet', toggle(s.quiet_mode?.active));
    reading('guard', toggle(g.guard_mode_engaged));
    reading('lock', toggle(g.sleep_locked, 'Locked', 'Unlocked'));
    // Only the bounded display names in voice_route.py identify a route.
    // Neither voice_path nor /routing provides proof of an active call.
    reading('preferred', route.preferred);
    reading('active', active, 'live');
    reading('scope', pick({lan: 'LAN', device: 'Device', cloud: 'Cloud'}, route.scope));
    reading('latency', active ? value(route.latency_ms, ' ms') : null);
    const note = find('#ops-reason');
    note.textContent = !s.online ? 'Waiting for a fresh Guardian update.'
      : route.reason || (active ? 'Reported by the voice session.' : 'No active route confirmed.');
    note.dataset.tone = s.online && route.reason ? 'warn' : '';
  });

  const filters = root.querySelectorAll('[data-filter]');
  const windowSelect = find('#ops-window');
  const list = find('#ops-list');
  const more = find('#ops-more');
  let filter = 'All', rows = [], limit = 12, coverage = '';
  const types = {
    wake: ['Voice', 'Wake word detected'], voice: ['Voice', 'Speech received'],
    say: ['Voice', 'Assistant speech'], noise: ['Alerts', 'Ambient noise detected'],
    notify: ['Alerts', 'Notification delivered'], state: ['Modes', 'Guardian state changed'],
    quiet: ['Modes', 'Automatic quiet mode'], dance: ['Motion', 'Dance played'],
    emotion: ['Motion', 'Expression played']
  };
  const modes = {active: 'Active', guard: 'Guard', sleep: 'Sleep', chat: 'Chat',
    statue: 'Statue', statue_rest: 'Statue at rest'};
  function eventType(e, fromHistory) {
    if (!fromHistory) return pick(types, e.kind) || (e.lane === 'moves' ? ['Motion', 'Movement recorded'] : null);
    if (e.kind === 'mode') {
      const next = pick(modes, e.to);
      return ['Modes', next ? 'Mode changed to ' + next : 'Mode changed'];
    }
    if (e.kind === 'wake') {
      const source = pick({wave: 'Wave', noise: 'Noise', wake_word: 'Wake word'}, e.source);
      return ['Voice', (source || 'Wake signal') + ' detected'];
    }
    const name = pick({quiet: 'Quiet mode', cap: 'Volume cap'}, e.kind);
    if (name && typeof e.active === 'boolean') return ['Modes', name + (e.active ? ' enabled' : ' ended')];
    return null;
  }
  function drawEvents() {
    const matches = rows.filter(row => filter === 'All' || row.group === filter);
    const count = matches.length;
    const summary = count ? Math.min(limit, count) + ' of ' + count + ' · Newest first'
      : coverage === 'Event feeds unavailable' || coverage === 'Refreshing' ? '' : 'No matching events';
    find('#ops-count').textContent = [coverage, summary].filter(Boolean).join(' · ');
    const entries = matches.slice(0, limit).map(row => {
      const li = node('li');
      li.dataset.lane = row.group;
      const time = node('time', clock(row.ts));
      time.dateTime = new Date(row.ts * 1000).toISOString();
      li.append(time, node('i'), node('strong', row.title), node('span', row.group, 'ops-note'));
      return li;
    });
    list.replaceChildren(...entries);
    more.hidden = matches.length <= limit;
  }
  function timeline(feed, history) {
    const recent = Array.isArray(feed?.events) ? feed.events : null;
    const changes = Array.isArray(history?.events) ? history.events : null;
    coverage = !recent && !changes ? 'Event feeds unavailable' : !recent ? 'Only mode history available'
      : !changes ? 'Mode history unavailable' : history.truncated || recent.length >= 200 ? 'Limited history' : '';
    rows = [];
    for (const source of [changes, recent]) {
      for (const e of source || []) {
        if (!clock(e?.ts)) continue;
        const type = eventType(e, source === changes);
        if (!type) continue;
        // A wake can appear on both feeds. Prefer the structured mode record.
        if (source === recent && e.kind === 'wake' &&
            changes?.some(c => c?.kind === 'wake' && Math.abs(c.ts - e.ts) < 1)) continue;
        rows.push({ts: e.ts, group: type[0], title: type[1]});
      }
    }
    rows.sort((a, b) => b.ts - a.ts);
    drawEvents();
  }
  for (const button of filters) button.addEventListener('click', () => {
    filter = button.dataset.filter;
    for (const option of filters) option.setAttribute('aria-pressed', String(option === button));
    limit = 12;
    drawEvents();
  });
  more?.addEventListener('click', () => { limit += 24; drawEvents(); });
  windowSelect?.addEventListener('change', () => {
    limit = 12;
    rows = [];
    coverage = 'Refreshing';
    drawEvents();
    refreshPanels();
  });

  function health(data) {
    const stamp = clock(data?.ts);
    find('[data-source="health"]').textContent = stamp ? 'Snapshot at ' + stamp + ' local time' : 'Snapshot unavailable';
    const audio = data?.audio || {};
    const load = data?.load || {};
    reading('temp', value(load.temp_c, ' °C'));
    reading('load', value(load.load_avg?.[0]));
    reading('ram', value(load.ram_mb?.used, ' MB'));
    reading('motors', data?.guardian?.online === true ? pick({on: 'On', off: 'Off'}, data.guardian.motors) : null);
    reading('resyncs', value(audio.mic_resyncs));
    reading('dropped', value(audio.mic_dropped_speech_ms, ' ms'));
    reading('underruns', value(audio.speaker_underruns));
    reading('played', value(audio.reply_played_s, ' s'));
    const turns = find('#ops-turns');
    if (!turns) return;
    const recent = Array.isArray(data?.turns) ? data.turns.slice(0, 5) : [];
    turns.replaceChildren(...recent.map(t => {
      const turn = node('div');
      const first = value(t?.first_audio_s, ' s') ?? 'unknown';
      const total = value(t?.total_s, ' s') ?? 'unknown';
      turn.append(node('strong', (clock(t?.at) || 'Time unknown') + (t?.error ? ' · Error' : '')),
        node('span', 'First audio ' + first + ' · Total ' + total, 'ops-note'));
      return turn;
    }));
    if (!recent.length) turns.append(node('p', 'No recent turn data available.', 'ops-note'));
  }
  const services = {reachy_daemon: 'Reachy daemon', network_tts: 'Speech synthesis',
    audiohub_amd: 'AudioHub', local_stt: 'Speech recognition', litellm_proxy: 'Language model proxy',
    vision_llm: 'Vision', home_assistant: 'Home Assistant', hermes_core: 'Hermes Core',
    hermes_secondary: 'Hermes secondary'};
  const engines = {tts: 'Speech synthesis', expression_llm: 'Expressions', conversation: 'Conversation',
    wakeword_stt: 'Wake words', mcp_bridges: 'MCP bridges', agents: 'Agents'};
  function table(id, data, describe) {
    const el = find(id);
    const items = Array.isArray(data) ? data : [];
    const lines = items.map(row => describe(row || {}));
    if (!lines.length) lines.push(['Records', Array.isArray(data) ? 'None reported' : 'Unavailable']);
    el.replaceChildren(...lines.map(([label, text, warn]) => {
      const line = node('div');
      const dd = node('dd', text || 'Unknown');
      if (warn) dd.dataset.tone = 'warn';
      line.append(node('dt', label), dd);
      return line;
    }));
  }
  function serviceResults(data, routes) {
    table('#ops-attempts', data?.services, row => [
      pick(services, row.id) || 'Other service',
      [pick({successful: 'Succeeded', failed: 'Failed', not_tried: 'Not checked'}, row.status) || 'Unknown',
        clock(row.last_attempt_ts), value(row.latency_ms, ' ms')].filter(Boolean).join(' · '),
      row.status === 'failed'
    ]);
    table('#ops-engines', routes?.engines, row => [
      pick(engines, row.engine) || 'Other engine',
      (pick({local: 'Local', network: 'Network', noop: 'Disabled', unavailable: 'Unavailable'}, row.kind)
        || 'Unknown') + (row.severity === 'warn' ? ' · Check setup' : ''),
      row.severity === 'warn'
    ]);
  }

  const refresh = find('#ops-refresh');
  const get = path => R.get(path).catch(() => null);
  let version = 0, timer;
  async function refreshPanels() {
    clearTimeout(timer);
    const seq = ++version;
    if (document.hidden) return;
    refresh.disabled = true;
    try {
      if (list) {
        const query = '?since_s=' + windowSelect.value + '&limit=200';
        const events = await Promise.all([get('/events' + query), get('/events/modes' + query)]);
        if (seq === version) timeline(...events);
      } else if (['services', 'voice'].includes(R.section)) {
        const paths = ['/health/panel.json'];
        if (R.section === 'services') paths.push('/api/status', '/routing');
        const [panel, results, routes] = await Promise.all(paths.map(get));
        if (seq !== version) return;
        health(panel);
        if (R.section === 'services') serviceResults(results, routes);
      }
    } finally {
      if (seq === version) {
        refresh.disabled = false;
        if (list) timer = setTimeout(refreshPanels, 15000);
      }
    }
  }
  refresh.addEventListener('click', () => { R.refresh(); refreshPanels(); });
  document.addEventListener('visibilitychange', refreshPanels);
  refreshPanels();
})();
