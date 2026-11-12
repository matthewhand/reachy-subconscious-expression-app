(() => {
  'use strict';

  const panel = document.querySelector('[data-testid="mode-history"]');
  if (!panel) return;
  const schedule = panel.querySelector('[data-history-schedule]');
  const status = panel.querySelector('[data-history-status]');
  const chart = panel.querySelector('[data-history-chart]');
  const recent = panel.querySelector('[data-history-recent]');
  const ns = 'http://www.w3.org/2000/svg';
  const modes = {
    sleep: ['Sleep', '#6479cc'], statue: ['Statue', '#3699a0'],
    statue_rest: ['Statue rest', '#287e62'], chat: ['Chat', '#9470cf'],
    guard: ['Guard', '#b67a33'], active: ['Active', '#5a89b6'],
    unknown: ['Unknown', '#79828e'],
  };
  const wakes = {
    wake_word: ['Wake word', '#9470cf'],
    wave: ['Wave', '#3699a0'],
    noise: ['Sustained noise', '#b67a33'],
  };
  const reasons = {
    boot: 'startup', idle: 'idle timeout', llm_tool: 'voice tool',
    webui: 'dashboard', operator: 'operator', wake_word: 'wake word',
    wave: 'wave', noise: 'sustained noise', schedule: 'schedule',
    timed_sleep: 'timed sleep', motor_rest: 'motors rested',
    motor_wake: 'motors awake', estop: 'e-stop', chat_start: 'chat started',
    chat_end: 'chat ended', guard: 'patrol', look_at: 'look at',
  };
  const formatTime = new Intl.DateTimeFormat(undefined, {hour: 'numeric', minute: '2-digit'});
  let loading = false;

  function svg(tag, attrs) {
    const node = document.createElementNS(ns, tag);
    for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, value);
    return node;
  }

  function eventText(row) {
    if (row.kind === 'mode') {
      const label = (modes[row.to] || modes.unknown)[0];
      return reasons[row.reason] ? label + ' · ' + reasons[row.reason] : label;
    }
    if (row.kind === 'wake') {
      const item = wakes[row.source];
      return item ? item[0] + (row.model ? ' · ' + row.model.replaceAll('_', ' ') : '') : '';
    }
    if (row.kind === 'quiet') return row.active ? 'Quiet lock set' : 'Quiet lock cleared';
    return row.active ? 'Volume capped' + (row.volume_pct == null ? '' : ' at ' + row.volume_pct + '%') : 'Volume cap ended';
  }

  function lane(label) {
    const wrapper = document.createElement('div');
    wrapper.className = 'mode-history__lane';
    wrapper.textContent = label;
    const track = svg('svg', {viewBox: '0 0 1000 12', preserveAspectRatio: 'none',
      role: 'img', 'aria-label': label});
    track.append(svg('rect', {width: 1000, height: 12, fill: 'currentColor', opacity: 0.12}));
    wrapper.append(track);
    chart.append(wrapper);
    return track;
  }

  function mark(track, x, width, color, label) {
    const bar = svg('rect', {x, width, height: 12, fill: color});
    const title = svg('title', {});
    title.textContent = label;
    bar.append(title);
    track.append(bar);
  }

  function render(data) {
    const rows = data.events;
    const config = data.schedule;
    schedule.textContent = config.enabled
      ? 'Scheduled quiet hours ' + config.start + '–' + config.end + ' · volume cap ' + config.volume_pct + '%'
      : 'Quiet-hours schedule is off';
    status.textContent = !rows.length && !data.anchors.length
      ? 'No recorded history yet.'
      : data.truncated ? 'Showing the most recent recorded events.' : '';
    chart.replaceChildren();
    recent.replaceChildren();
    if (!rows.length && !data.anchors.length) return;

    const position = ts => Math.max(0, Math.min(1000, 1000 * (ts - data.start) / (data.end - data.start)));
    const coverage = data.truncated && rows.length ? rows[0].ts : data.start;
    for (const [kind, name, color] of [
      ['mode', 'Operating mode', null], ['quiet', 'Sleep (quiet) lock', '#3699a0'],
      ['cap', 'Night volume cap', '#6479cc'],
    ]) {
      const track = lane(name);
      const anchor = data.truncated ? [] : data.anchors.filter(row => row.kind === kind);
      const changes = [...anchor, ...rows.filter(row => row.kind === kind)];
      changes.forEach((row, i) => {
        if (kind === 'mode' ? row.to === 'unknown' : !row.active) return;
        const x = position(Math.max(coverage, row.ts));
        const end = position(changes[i + 1]?.ts ?? data.end);
        const paint = color || (modes[row.to] || modes.unknown)[1];
        if (end > x) mark(track, x, end - x, paint, eventText(row));
      });
    }
    const wake = lane('Wake detections');
    for (const row of rows) {
      if (row.kind === 'wake' && wakes[row.source]) {
        const x = Math.min(996, position(row.ts));
        mark(wake, x, 4, wakes[row.source][1], eventText(row));
      }
    }
    const axis = document.createElement('div');
    axis.className = 'mode-history__axis';
    for (const label of [formatTime.format(data.start * 1000), 'Now']) {
      const tick = document.createElement('span');
      tick.textContent = label;
      axis.append(tick);
    }
    chart.append(axis);
    for (const row of rows.slice(-8).reverse()) {
      const text = eventText(row);
      if (!text) continue;
      const entry = document.createElement('li');
      entry.textContent = formatTime.format(row.ts * 1000) + ' · ' + text;
      recent.append(entry);
    }
  }

  async function refresh() {
    if (loading || !panel.open || document.hidden) return;
    loading = true;
    try {
      const response = await window.reachyFetch('/events/modes', {cache: 'no-store'});
      if (!response.ok) throw new Error('History request failed');
      render(await response.json());
    } catch (_) {
      schedule.textContent = '';
      status.textContent = 'Mode history is unavailable.';
      chart.replaceChildren();
      recent.replaceChildren();
    } finally {
      loading = false;
    }
  }

  panel.addEventListener('toggle', refresh);
  document.addEventListener('visibilitychange', refresh);
  window.setInterval(refresh, 60000);
})();
