(() => {
  'use strict';
  const R = window.Reachy;
  const section = R.section;
  const byId = id => document.getElementById('st-' + id);
  const fields = byId('fields');
  const key = 'reachy.studio.v1.';
  const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);
  const make = (tag, text, className) => {
    const el = document.createElement(tag);
    if (text != null) el.textContent = text;
    if (className) el.className = className;
    return el;
  };
  function readLocal(name, fallback) {
    try { return JSON.parse(localStorage.getItem(key + name)) ?? fallback; }
    catch { return fallback; }
  }
  function saveLocal(name, value) {
    try { localStorage.setItem(key + name, JSON.stringify(value)); return true; }
    catch { R.notify('Storage is unavailable. Changes could not be saved.', 'error'); return false; }
  }
  function select(parent, title, choices, value, change) {
    const label = make('label', title);
    const input = make('select');
    choices.forEach(([id, text, disabled]) => {
      const option = new Option(text, id);
      option.disabled = !!disabled;
      input.add(option);
    });
    input.value = value;
    input.onchange = () => change(input.value);
    label.append(input);
    parent.append(label);
    return label;
  }
  function pick(title, text, active, click) {
    const button = make('button', null, 'st-pick');
    button.type = 'button';
    button.append(make('strong', title), make('small', text));
    button.setAttribute('aria-pressed', String(active));
    button.onclick = click;
    return button;
  }

  function portrait() {
    const names = ['active', 'guard', 'puppet', 'sleep'];
    let cover = readLocal('cover');
    if (!names.includes(cover)) cover = 'active';
    const choices = document.querySelectorAll('.studio [data-shot]');
    function show(name) {
      const photo = byId('portrait');
      photo.src = '/static/mode-poses/' + name + '.jpg';
      photo.alt = 'Reachy Mini, ' + name + ' pose reference';
      choices.forEach(button => {
        button.setAttribute('aria-pressed', String(button.dataset.shot === name));
        button.onclick = () => show(button.dataset.shot);
      });
      if (section !== 'poses') return;
      byId('cover-info').textContent = 'Studio cover · ' + cover;
      byId('cover').disabled = name === cover;
      byId('cover').onclick = () => {
        if (saveLocal('cover', name)) {
          cover = name;
          show(name);
        }
      };
    }
    show(cover);
  }

  function home() {
    portrait();
    R.get('/personas/current').then(p => {
      byId('name').textContent = p.name || 'Reachy';
      byId('bio').textContent = p.description || p.wake_emotion || 'Current character';
    }).catch(() => { byId('bio').textContent = 'Current persona unavailable.'; });
    const sheet = byId('profile');
    R.get('/voice_profiles').then(data => {
      const profile = data.default.profile;
      for (const [id, title] of Object.entries({persona:'Persona',pipeline:'Pipeline',stt:'Recognition',tts:'Speech'})) {
        const row = make('div');
        const value = id === 'persona' ? data.default.persona_name || profile[id] : profile[id];
        row.append(make('dt', title), make('dd', data.default.missing?.[id] ? 'Unavailable' : value || 'Inherited'));
        sheet.append(row);
      }
    }).catch(() => { sheet.textContent = 'Profile unavailable.'; });
  }

  // Store drafts only for this tab. A draft contains its baseline so a reload
  // cannot silently rebase old choices onto someone else's new settings.
  function editor(config) {
    const {base, render, preview, read, write, review} = config;
    const draftKey = key + (config.name || section);
    const note = byId('note');
    let saved;
    try { saved = JSON.parse(sessionStorage.getItem(draftKey)); } catch { /* Optional browser storage. */ }
    let stale = saved && !same(saved.base, base);
    let value = {...(saved?.value || base)};
    function update() {
      const dirty = !same(value, base);
      const problem = config.validate?.(value);
      byId('preview-title').textContent = dirty ? 'Draft preview' : 'Saved configuration';
      byId('preview').textContent = preview(value);
      byId('review').disabled = !dirty || !!problem || !!stale;
      byId('save').disabled = !!stale || !dirty || same(value, saved?.value);
      byId('discard').disabled = !dirty && !saved;
      note.textContent = stale ? 'Settings have changed. Discard this old draft and start again.' :
        problem || (same(value, saved?.value) ? 'Draft saved in this tab only.' :
          dirty ? 'Unsaved edits. Save draft keeps them in this tab only.' : 'Save a draft in this tab or review changes to apply them.');
    }
    function draw() {
      fields.replaceChildren();
      render(value, update);
      update();
    }
    function confirming(show) {
      byId('actions').hidden = show;
      fields.inert = show;
      if (byId('prompt')) byId('prompt').disabled = show;
      byId('confirm').hidden = !show;
      if (show) byId('confirm').querySelector('h2').focus();
    }
    byId('save').onclick = () => {
      try {
        const next = {base, value:{...value}};
        sessionStorage.setItem(draftKey, JSON.stringify(next));
        saved = next;
        update();
      } catch { note.textContent = 'Draft storage is unavailable. Keep this page open.'; }
    };
    byId('discard').onclick = () => {
      try { sessionStorage.removeItem(draftKey); } catch { /* No saved draft available. */ }
      saved = stale = null;
      value = {...base};
      draw();
    };
    byId('review').onclick = () => {
      byId('changes').textContent = review(value);
      confirming(true);
      note.textContent = 'Only Apply to Reachy will change the saved configuration.';
    };
    byId('back').onclick = () => {
      confirming(false);
      update();
      byId('review').focus();
    };
    byId('apply').onclick = async () => {
      byId('apply').disabled = byId('back').disabled = true;
      let submitted = false;
      try {
        // Recheck just before submitting. The legacy endpoints do not offer
        // compare-and-swap, so do not imply an atomic write.
        if (!same(await read(), base)) {
          note.textContent = 'Settings changed elsewhere. Reload before applying. No changes sent.';
          return;
        }
        submitted = true;
        const response = await write({...value});
        if (!response.ok || !same(await read(), value)) {
          note.textContent = 'Could not verify the saved settings. Reload to check them before editing.';
          return;
        }
        try { sessionStorage.removeItem(draftKey); } catch { /* Optional storage. */ }
        R.notify('Configuration saved and verified.', 'success');
        await load();
      } catch {
        note.textContent = submitted ? 'Save could not be verified. Reload to check permissions and current settings.' :
          'Unable to recheck settings. Nothing sent.';
      } finally {
        byId('apply').disabled = byId('back').disabled = false;
        confirming(false);
      }
    };
    draw();
  }

  async function voices() {
    const names = {persona:'Persona',pipeline:'Pipeline',stt:'Speech recognition',llm:'Language model',
      llm_fallback:'Fallback model',tts:'Speech synthesis',diarizer:'Speaker identification'};
    const [profiles, {options}] = await Promise.all([R.get('/voice_profiles'), R.get('/voice_profiles/options')]);
    const profile = profiles.default;
    // PUT replaces the whole target. Only the default profile has unambiguous
    // provenance. Never turn an inherited value into an explicit override.
    function saved(data) {
      return Object.fromEntries(Object.keys(names).map(field => {
        if (!data.sources?.[field]) throw Error('Unknown field source');
        const value = data.sources[field] === 'saved' ? data.profile[field] : '';
        return [field, data.missing?.[field] || value];
      }));
    }
    const base = saved(profile);
    const find = (field, id) => options[field].find(o => o.id === id);
    const label = (field, id) => {
      if (!id) return 'Inherit';
      const opt = find(field, id);
      if (!opt) return id + ' · unavailable';
      return opt.label + ' · ' + opt.egress + (!opt.allowed ? ' · restricted' : opt.health === 'down' ? ' · offline' : '');
    };
    function changes(value) {
      return Object.keys(names).filter(f => value[f] !== base[f])
        .map(f => names[f] + ' · ' + label(f, base[f]) + ' → ' + label(f, value[f])).join('\n');
    }
    editor({
      base,
      render(value, update) {
        const grid = make('div', null, 'st-grid');
        for (const [field, title] of Object.entries(names)) {
          const choices = [['', 'Inherit'], ...options[field].map(o => [o.id, label(field, o.id), !o.allowed])];
          if (value[field] && !find(field, value[field])) choices.push([value[field], label(field, value[field]), true]);
          const control = select(grid, title, choices, value[field], id => { value[field] = id; update(); });
          control.append(make('small', 'Current · ' + (profile.missing?.[field] || profile.profile[field] || 'Unset')));
        }
        fields.append(grid);
      },
      validate(value) {
        const bad = Object.keys(names).find(f => value[f] && !find(f, value[f])?.allowed);
        return bad ? 'Replace the unavailable or restricted choice for ' + names[bad] + ' before applying.' : '';
      },
      preview: value => changes(value) || 'Processing scope · ' + (profile.worst_egress || 'Unknown'),
      review: value => 'Update the default profile. Inherit removes the saved override.\n' + changes(value),
      read: async () => saved((await R.get('/voice_profiles')).default),
      write: value => R.json('PUT', '/voice_profiles/default/default', value)
    });
  }

  function cards(items, field, value, update) {
    const grid = make('div', null, 'st-picks');
    for (const [id, title, info] of items) {
      const button = pick(title, info, value[field] === id, () => {
        value[field] = id;
        for (const item of grid.children) item.setAttribute('aria-pressed', String(item === button));
        update();
      });
      grid.append(button);
    }
    fields.append(grid);
  }
  async function personas() {
    const read = async () => ({id:(await R.get('/personas/current')).id});
    const [base, {personas:list}] = await Promise.all([read(), R.get('/personas/list')]);
    const describe = ({id}) => {
      const p = list.find(item => item.id === id);
      return p ? p.name + ' · Wake expression · ' + (p.wake_emotion || 'None') : 'Character unavailable';
    };
    editor({
      base, read,
      render(value, update) {
        fields.append(make('p', 'Current · ' + describe(base)));
        cards(list.map(p => [p.id, p.name, p.description]), 'id', value, update);
      },
      validate: value => list.some(p => p.id === value.id) ? '' : 'Choose an available persona.',
      preview: describe,
      review: value => describe(value) + '\nChanges the current persona and may update the announcement voice. A profile can override this selection.',
      write: value => R.post('/personas/select', {name:value.id})
    });
  }

  async function prompts() {
    const picker = byId('prompt');
    const name = picker.value;
    const path = '/prompts/default?name=' + encodeURIComponent(name);
    const data = await R.get(path);
    const effect = name === 'Chat prompt' ? 'Takes effect after a chat thread restart.' : 'Takes effect on the next expression request.';
    editor({
      name, base:{text:data.current},
      render(value, update) {
        const label = make('label', name);
        const input = make('textarea');
        input.value = value.text;
        input.oninput = () => { value.text = input.value; update(); };
        label.append(input);
        const original = make('details');
        const summary = make('summary', 'Compare with original');
        const stock = make('p', data.default || 'Original unavailable');
        const use = make('button', 'Copy original into draft', 'btn');
        use.disabled = !data.default;
        use.onclick = () => { input.value = value.text = data.default; update(); input.focus(); };
        original.append(summary, stock, use);
        fields.append(label, original);
      },
      validate: value => value.text?.trim() ? '' : 'Enter some instructions.',
      preview: value => value.text.length + ' characters · ' + effect,
      review: value => 'Replace ' + name + ' with the following text? ' + effect + '\n\n' + value.text,
      read: async () => ({text:(await R.get(path)).current}),
      write: value => R.post('/prompts/save', {name, text:value.text})
    });
    picker.onchange = load;
  }

  async function intros() {
    const path = '/notify/intro_pool_mode';
    const data = await R.get(path);
    const items = [
      ['by_source', 'Match the sender', 'Use a gesture associated with the notification source.'],
      ['fixed', 'Thoughtful', 'Start with the same thoughtful1 gesture each time.'],
      ['random_pool', 'Surprise me', 'Pick from all available intro gestures.']
    ].filter(([id]) => data.modes.includes(id));
    const describe = ({mode}) => items.find(([id]) => mode === id)?.[1] || mode;
    editor({
      base:{mode:data.mode},
      render(value, update) {
        fields.append(make('p', 'Current · ' + describe(data)));
        cards(items, 'mode', value, update);
      },
      preview: describe,
      review: value => 'Future notification intros · ' + describe(value),
      read: async () => ({mode:(await R.get(path)).mode}),
      write: value => R.json('POST', path, value)
    });
  }

  async function audio() {
    const path = '/primitives/animation_audio';
    const data = await R.get(path);
    const names = {all:'All animations',sound:'Allowed sound cues',silent:'Silent pool'};
    editor({
      base:{pick_filter:data.pick_filter},
      render(value, update) {
        fields.append(make('p', 'Master sound · ' + (data.enabled ? 'On' : 'Off') + '  /  Current filter · ' + names[data.pick_filter]));
        select(fields, 'Selection filter', Object.entries(names), value.pick_filter, id => { value.pick_filter = id; update(); });
        const cues = make('div', null, 'st-cues');
        cues.tabIndex = 0;
        for (const item of data.with_sound) {
          cues.append(make('p', item.name + ' · ' + (item.sound_allowed ? 'Allowed' : 'Muted')));
        }
        fields.append(make('h2', data.with_sound.length + ' sound cues'), cues);
      },
      preview(value) {
        const count = data.with_sound.filter(cue => cue.sound_allowed).length;
        const all = data.silent.length + data.with_sound.length;
        const size = {all,sound:count,silent:all-count}[value.pick_filter];
        return size + ' eligible animations. The master sound setting stays ' + (data.enabled ? 'on.' : 'off.');
      },
      review: value => 'Use ' + names[value.pick_filter] + ' for future picks. Individual cue permissions stay unchanged.',
      read: async () => ({pick_filter:(await R.get(path)).pick_filter}),
      write: value => R.json('PUT', path, value)
    });
  }

  async function expressions() {
    const data = await R.get('/primitives');
    const items = [...data.emotions.map(item => ({...item, kind:'Emotion'})),
      ...data.dances.map(item => ({...item, kind:'Dance'}))];
    const grid = make('div', null, 'st-grid');
    const label = make('label', 'Search');
    const search = make('input');
    search.type = 'search';
    search.placeholder = 'Name or description';
    search.oninput = show;
    label.append(search);
    grid.append(label);
    let group = '', mood = '';
    const shortlist = new Set(readLocal('shortlist', []));
    select(grid, 'Collection', [['','All'],['Emotion','Emotions'],['Dance','Dances'],['saved','Shortlist']], '',
      value => { group = value; show(); });
    select(grid, 'Mood', [['','All moods'], ...data.mood_categories.map(id => [id,id])], '',
      value => { mood = value; show(); });
    const info = make('p');
    info.setAttribute('role', 'status');
    const list = make('div', null, 'st-list');
    fields.append(grid, info, list);
    function show() {
      list.replaceChildren();
      const term = search.value.toLowerCase().trim();
      let saved = 0;
      for (const item of items) {
        const id = item.kind + '/' + item.name;
        const active = shortlist.has(id);
        if (active) saved++;
        if (group === 'saved' ? !active : group && group !== item.kind) continue;
        if ((mood && item.mood_category !== mood) || !(item.name + ' ' + item.description).toLowerCase().includes(term)) continue;
        const button = make('button', null, 'st-pick');
        const details = make('span', item.name);
        details.append(make('small', [item.kind, item.mood_category, item.plays_sound ? 'Sound' : 'Silent'].filter(Boolean).join(' · ')));
        if (item.description) details.append(make('small', item.description));
        button.append(details, make('strong', active ? 'Saved' : '+ Save'));
        button.setAttribute('aria-pressed', String(active));
        button.onclick = () => {
          const index = Array.from(list.children).indexOf(button);
          if (active) shortlist.delete(id); else shortlist.add(id);
          if (!saveLocal('shortlist', [...shortlist])) {
            if (active) shortlist.add(id); else shortlist.delete(id);
            return;
          }
          show();
          (list.children[index] || list.lastElementChild || search).focus({preventScroll:true});
        };
        list.append(button);
      }
      info.textContent = list.children.length + ' matches · ' + saved + ' shortlisted';
    }
    show();
  }

  async function load() {
    const loading = byId('loading');
    const area = byId('editor');
    loading.hidden = false;
    area.hidden = true;
    loading.textContent = 'Reading settings…';
    fields.replaceChildren();
    try {
      await ({voices, personas, prompts, expressions, audio, intros})[section]();
      loading.hidden = true;
      area.hidden = false;
    } catch {
      loading.textContent = 'Settings unavailable. ';
      const retry = make('button', 'Retry', 'btn');
      retry.onclick = load;
      loading.append(retry);
    }
  }
  if (section === 'home') home();
  else if (section === 'poses') portrait();
  else load();
})();
