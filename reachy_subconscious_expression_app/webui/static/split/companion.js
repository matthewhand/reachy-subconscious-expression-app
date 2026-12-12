(() => {
  'use strict';
  const R = window.Reachy;
  const root = document.querySelector('.cp');
  const $ = selector => root.querySelector(selector);
  const controls = [...root.querySelectorAll('[data-cp-action]')];
  const level = $('#cp-level');
  const schedule = $('#cp-schedule');
  const extra = {};
  let snapshot = {};
  let busy = false;
  let prompt = null;
  let volumeEdited = false;

  function show(key, text) {
    const el = $('[data-cp-field="' + key + '"]');
    if (el) el.textContent = text || '—';
  }
  const human = value => String(value || '').replaceAll('_', ' ');
  function remaining(seconds) {
    return Number.isFinite(seconds) ? ' · ' + Math.ceil(seconds / 60) + ' min left' : '';
  }

  function render() {
    const s = snapshot;
    const g = s.guardian || {};
    const route = s.route || {};
    const live = s.online === true;
    const stopped = live && g.motor_estop;
    const guard = live && g.guard_mode_engaged;
    const state = live ? g.state : null;
    const inCall = live && !guard && state !== 'SLEEPING' && (s.conscious?.alive ||
      ['LISTENING', 'SPEAKING', 'THINKING', 'MUTED', 'CONVERSING'].includes(state));
    const free = live && !stopped && !guard && !inCall && ['SLEEPING','IDLE'].includes(state);
    const allowed = extra.chat?.enabled;
    const listen = extra.listening?.enabled;
    const quiet = s.quiet_mode;
    const pct = extra.volume?.volume_pct;
    const validVolume = Number.isInteger(pct) && pct >= 0 && pct <= 100;
    const armed = !live ? 'Wake status unavailable' : stopped ? 'Wake words paused by E-stop' :
      g.sleep_locked ? 'Sleep locked' :
      g.wake_word_armed === true ? 'Wake words armed' :
      g.wake_word_armed === false ? 'Wake words paused' : 'Wake status unavailable';
    const silence = quiet?.active === true ? 'Quiet' + remaining(quiet.seconds_remaining) :
      quiet?.active === false ? 'Quiet mode off' : 'Quiet status unavailable';
    const names = {SLEEPING:'Sleeping', SPEAKING:'Speaking', LISTENING:'Listening',
      CONVERSING:'In a call', MUTED:'Muted', THINKING:'Thinking', IDLE:s.subconscious?.motors_at_rest ? 'Resting' : 'Idle'};
    const block = !live ? 'Waiting for a fresh Guardian update.' :
      stopped ? 'Motor E-stop is engaged.' : guard ? 'Exit Guard before switching modes.' :
      inCall ? 'Hang up before switching modes.' : !free ? 'Waiting for a stable mode.' : '';

    root.dataset.status = stopped ? 'stopped' : live ? 'online' : 'offline';
    show('guardian', live ? 'Guardian online' : 'Guardian unavailable');
    show('state', stopped ? 'E-stopped' : !live ? 'Offline' : guard ? 'Guarding' : names[state] || 'Unknown');
    show('story', stopped || !live ? block : guard ? 'Guard mode is active.' :
      inCall ? (route.active ? 'Talking with ' + route.active + '.' : 'A conversation is in progress.') :
      g.sleep_locked ? 'Sleep locked' + remaining(g.timed_sleep_remaining_s) :
      state === 'SLEEPING' ? 'Manage wake words and sleep in Rest.' :
      s.current_persona?.name ? 'Current persona · ' + s.current_persona.name : 'Choose a mode below.');
    show('summary', [armed, silence].join(' · '));
    show('active', live ? route.active : null);
    show('preferred', route.preferred);
    show('reason', route.reason);
    show('persona', s.current_persona?.name);
    show('armed', armed + (extra.words?.default ? ' · Default phrase “' + human(extra.words.default) + '”' : ''));
    show('quiet', silence);
    show('speaker', extra.volume?.speakers_muted ? 'Muted' : validVolume ? pct + '%' : null);
    show('guard', live ? guard ? 'On' : 'Off' : 'Unknown');
    show('guardNote', guard ? 'Open the viewer for patrol controls.' : block || 'Start Guard to watch the room.');
    show('motion', block || 'Keep the space around Reachy clear before changing modes.');
    show('sleep', block || (state === 'SLEEPING' ? armed + remaining(g.timed_sleep_remaining_s) :
      'Choose how long Reachy should rest.'));
    show('call', (allowed === true ? 'Calls allowed. ' : allowed === false ? 'Calls disabled. ' :
      'Call settings unavailable. ') + (inCall && !stopped ? 'Call in progress.' : block));

    if (level) {
      level.disabled = busy || !validVolume;
      if (!volumeEdited && validVolume) level.value = pct;
      $('#cp-output').value = validVolume ? level.value + '%' : '—';
    }

    const enabled = {
      call: free && allowed === true, block: allowed === true, allow: allowed === false,
      quiet: quiet?.active === false, resume: quiet?.active === true, volume: validVolume && volumeEdited,
      guard: free, leave: guard && !stopped, sleep: free && state !== 'SLEEPING', nap: free,
      wake: free && state === 'SLEEPING', listen: live && !stopped && !inCall && listen === false,
      pause: live && listen === true, statue: free, animated: free, rest: free && !g.sleep_locked
    };
    const hidden = {quiet:quiet?.active === true, resume:quiet?.active !== true,
      guard, leave:!guard, pause:listen !== true, listen:listen === true,
      block:allowed !== true, allow:allowed === true};
    for (const btn of controls) {
      const id = btn.dataset.cpAction;
      btn.hidden = !!hidden[id];
      btn.disabled = busy || !enabled[id];
    }
    if (prompt?.source.disabled || prompt?.source.hidden) dismiss();
  }

  // Browsing a page only reads the state relevant to that page.
  const paths = {volume:'/audio/volume', chat:'/control/conversation',
    words:'/wake_words/armed', listening:'/listening'};
  const fields = {home:['volume'], talk:['volume','chat','words'],
    rest:['listening','words'], routines:['words']};
  async function readExtras() {
    await Promise.all((fields[R.section] || []).map(async key => {
      try { extra[key] = await R.get(paths[key]); }
      catch { extra[key] = null; }
    }));
  }

  async function apply(send, success) {
    if (busy) return;
    busy = true;
    render();
    try {
      const result = await send();
      R.notify(typeof success === 'function' ? success(result) : success, 'success');
      await Promise.allSettled([R.refresh(), readExtras()]);
    } catch (err) {
      R.notify(err.message || 'Could not confirm this change.', 'error');
    } finally {
      busy = false;
      render();
    }
  }

  function dismiss() {
    if (!prompt) return;
    clearTimeout(prompt.timer);
    prompt.row.remove();
    prompt = null;
  }

  // Keep Hang up and E-stop usable, including while a confirmation is pending.
  function confirmAction(source, message, send) {
    const row = document.createElement('div');
    row.className = 'cp-confirm';
    row.innerHTML = '<p></p><div class="cp-actions"><button type="button" class="btn">Cancel</button>' +
      '<button type="button" class="btn primary"></button></div>';
    row.firstChild.textContent = message;
    const [cancel, confirm] = row.querySelectorAll('button');
    confirm.textContent = 'Confirm · ' + source.textContent;
    cancel.onclick = () => { dismiss(); source.focus(); };
    confirm.onclick = () => {
      if (source.disabled || source.hidden || prompt?.source !== source) return;
      dismiss();
      send();
    };
    source.parentElement.append(row);
    prompt = {source, row, timer:setTimeout(dismiss, 30000)};
    cancel.focus();
  }

  const post = (path, payload) => R.json('POST', path, payload);
  const wake = (pad, chat = false) => R.post('/wake', {
    reason:'companion', conversation:String(chat), ...(pad ? {pad_view:pad} : {})
  });
  const commands = {
    quiet: [() => post('/notify/quiet', {seconds:1800}), 'Quiet mode set for 30 minutes.'],
    resume: [() => R.json('DELETE','/notify/quiet'), 'Quiet mode cleared.',
      'Held notifications may be spoken when quiet mode ends.'],
    volume: [() => post('/audio/volume', {volume_pct:Number(level.value)}),
      () => { volumeEdited = false; return 'Volume updated.'; }],
    allow: [() => post('/control/conversation',{enabled:true}), 'Calls allowed.'],
    block: [() => post('/control/conversation',{enabled:false}),
      r => r.hung_up ? 'Calls disabled. Hang-up requested.' : 'Calls disabled. Check for any active call.',
      'Disable calls and request an end to any current conversation?'],
    call: [() => wake('chat',true), r => r.conversation ? 'Call requested.' : 'Wake requested. Chat was blocked.',
      'Reachy can move and use its microphone and speaker. The selected voice may send audio off-device and incur charges.'],
    pause: [() => post('/listening',{enabled:false}), 'Wake words paused.'],
    listen: [() => post('/listening',{enabled:true}), 'Wake words enabled.',
      'Allow the wake-word listener to use the microphone?'],
    guard: [() => R.post('/guard/enter'), 'Guard requested.', 'Enable camera monitoring and allow patrol movements?'],
    leave: [() => R.post('/guard/exit'), 'Guard exit requested.'],
    wake: [() => wake(), 'Wake requested.'],
    sleep: [() => R.post('/sleep',{reason:'companion'}), 'Sleep requested.'],
    nap: [() => post('/sleep/timed',{duration_s:1800}), 'Timed sleep requested.'],
    statue: [() => wake('statue'), 'Statue mode requested.'],
    animated: [() => wake('animated'), 'Animated mode requested.',
      'Enable idle movement and set speaker playback to 0%? Make sure the area is clear.'],
    rest: [() => R.post('/statue_rest',{reason:'companion'}), 'Rest requested.']
  };
  for (const btn of controls) {
    btn.addEventListener('click', () => {
      dismiss();
      const id = btn.dataset.cpAction;
      const [send, success, warning] = commands[id];
      if (['volume','quiet','allow','pause'].includes(id)) apply(send, success);
      else confirmAction(btn, warning || 'This may move Reachy. Make sure the area is clear.',
        () => apply(send, success));
    });
  }
  level?.addEventListener('input', () => { volumeEdited = true; render(); });
  document.addEventListener('click', event => {
    if (event.target.closest('#estop, #hangup')) dismiss();
  });
  document.addEventListener('visibilitychange', () => { if (document.hidden) dismiss(); });

  function setSchedule(data) {
    show('schedule', data.enabled ?
      data.start + ' – ' + data.end + ' · ' + data.volume_pct + '%' +
        (data.sunday_end ? ' · Sunday until ' + data.sunday_end : '') : 'Night volume off');
    if (!schedule) return;
    for (const input of schedule.querySelectorAll('input')) {
      if (input.type === 'checkbox') input.checked = data[input.name] === true;
      else input.value = data[input.name] ?? '';
    }
    schedule.querySelector('fieldset').disabled = false;
  }
  schedule?.addEventListener('submit', event => {
    event.preventDefault();
    if (busy) return;
    const c = schedule.elements;
    const start = c.start.value, end = c.end.value, sunday_end = c.sunday_end.value;
    if (c.enabled.checked && start === end) return R.notify('Choose different start and end times.', 'error');
    if (sunday_end && !(start > end && sunday_end >= end && sunday_end < start)) {
      return R.notify('Sunday end must extend an overnight window. Clear it for a daily schedule.', 'error');
    }
    const body = {start, end, sunday_end, enabled:c.enabled.checked,
      volume_pct:Number(c.volume_pct.value), quiet_notifications:c.quiet_notifications.checked};
    const group = schedule.querySelector('fieldset');
    group.disabled = true;
    apply(() => post('/night_volume', body), data => {
      setSchedule(data);
      return 'Night volume schedule saved.';
    }).finally(() => { group.disabled = false; });
  });

  async function history(id, url, format) {
    const list = $(id);
    try {
      const data = await R.get(url);
      const rows = data.entries || data.events.slice().reverse();
      list.replaceChildren();
      for (const row of rows) {
        const item = document.createElement('li');
        const time = document.createElement('time');
        item.textContent = format(row);
        const date = new Date(row.ts * 1000);
        if (Number.isFinite(date.getTime())) {
          time.dateTime = date.toISOString();
          time.textContent = date.toLocaleString(undefined, {dateStyle:'medium',timeStyle:'short'});
          item.append(time);
        }
        list.append(item);
      }
    } catch {
      list.replaceChildren();
      const item = document.createElement('li');
      item.textContent = 'Activity unavailable.';
      list.append(item);
    }
    if (!list.childElementCount) {
      const item = document.createElement('li');
      item.textContent = 'No recent entries available.';
      list.append(item);
    }
  }

  show('date', new Date().toLocaleDateString(undefined,{weekday:'long',month:'long',day:'numeric'}));
  R.subscribe(state => { snapshot = state || {}; render(); });
  readExtras().then(render);
  if (['rest','routines'].includes(R.section)) {
    R.get('/night_volume').then(setSchedule).catch(() => show('schedule','Schedule unavailable'));
  }
  if (R.section === 'activity') {
    history('#cp-diary','/diary/data?limit=8', row =>
      [row.primitive, row.mode].filter(Boolean).map(human).join(' · '));
    history('#cp-history','/events/modes?limit=8', row => {
      if (row.kind === 'mode') return human(row.from) + ' → ' + human(row.to);
      if (row.kind === 'wake') return 'Wake · ' + human(row.model || row.source);
      return (row.kind === 'cap' ? 'Volume limit' : 'Quiet mode') + (row.active ? ' on' : ' off');
    });
  }
})();
