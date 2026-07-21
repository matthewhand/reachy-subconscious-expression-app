
function _reachyUrl(p) {
  try {
    if (typeof window !== 'undefined' && window.reachyUrl) return window.reachyUrl(p);
    var u = new URL(p, location.origin);
    var tok = new URLSearchParams(location.search).get('token');
    if (tok && !u.searchParams.has('token')) u.searchParams.set('token', tok);
    return u.toString();
  } catch (e) { return p; }
}
function _reachyFetch(p, init) { return fetch(_reachyUrl(p), init); }

// M44 — Express tab picker component (templates/express.html).
//
// Alpine component factory; the template passes the server-rendered
// catalog (same per-entry shape as GET /primitives: {name, description,
// mood_category}). All robot interaction goes through the existing safe
// /express/* REST family — this file never touches motors:
//   POST /express/preview          dry-run, nothing enqueued
//   POST /express/{kind}/{name}    enqueue one primitive by name
// Busy state comes from the M36 motor-state block on the shared
// /ws/state feed (wsState.signals.motor_controller) — the same read
// path the Signals tab uses.
window.expressPicker = (catalog) => ({
  catalog: catalog || { dances: [], emotions: [] },
  kind: 'dance',
  name: '',
  prosody: 'calm',
  intensity: 0.5,
  catalogQuery: '',
  /* QoL #4 — roving-tabindex focus cursor over the catalog grid. Index into
     filteredCatalog(); -1 means nothing focused yet. Kept distinct from the
     SELECTED primitive (name): you can arrow a focus ring around and only
     commit a selection on Enter/click. */
  focusedIndex: -1,
  previewBusy: false,
  fireBusy: false,
  preview: null,
  previewErr: null,
  fireMsg: null,
  fireOk: null,

  /* UX30 — WS staleness tracking. wsLastSeen is updated each time wsState
     changes; a 10-second watchdog flips wsStale so the Fire button is no
     longer permanently locked when the feed drops mid-play. */
  wsLastSeen: null,
  wsStale: false,

  init() {
    const l = this.list();
    if (l.length) this.name = l[0].name;

    // Watch the parent-scope wsState (shared from base.html) and record
    // the timestamp of each real update.
    this.$watch('wsState', () => { this.wsLastSeen = Date.now(); this.wsStale = false; });

    // 5-second interval: mark stale if no WS message arrived in 10 s.
    setInterval(() => {
      this.wsStale = this.wsLastSeen === null
        ? false   // never received anything — show offline, not stale
        : (Date.now() - this.wsLastSeen > 10_000);
    }, 5_000);
  },

  list() {
    return (this.kind === 'dance' ? this.catalog.dances : this.catalog.emotions) || [];
  },

  selected() {
    return this.list().find((e) => e.name === this.name) || null;
  },

  /* Browse-catalog grid. Returns the entries for the ACTIVE kind (same
     source as list() / the dropdown), filtered live by catalogQuery as a
     case-insensitive substring over name, mood_category, or description.
     An empty query returns the full list. */
  filteredCatalog() {
    const q = (this.catalogQuery || '').trim().toLowerCase();
    const all = this.list();
    if (!q) return all;
    return all.filter((e) => {
      const hay = [e.name, e.mood_category, e.description]
        .filter(Boolean).join(' ').toLowerCase();
      return hay.includes(q);
    });
  },

  /* Click-to-select from the grid: select this primitive so the existing
     dropdown + Preview/Fire reflect it. Reset any stale preview. Also sync
     the focus cursor to the picked card so keyboard nav resumes from here. */
  pickCard(entry) {
    if (!entry) return;
    this.name = entry.name;
    this.preview = null;
    this.previewErr = null;
    const i = this.filteredCatalog().findIndex((e) => e.name === entry.name);
    if (i >= 0) this.focusedIndex = i;
  },

  /* QoL #4 — clear the catalog filter (the × affordance + the ESC key). */
  clearCatalogQuery() {
    this.catalogQuery = '';
    this.focusedIndex = -1;
  },

  /* QoL #4 — keyboard navigation over the catalog grid (roving tabindex).
     Arrow keys move a focus ring; Enter/Space commit the selection. The
     grid is laid out with CSS auto-fill so the column count is dynamic; we
     measure it from the DOM so Up/Down jump a whole visual row. */
  gridColumns() {
    const grid = this.$refs.catalogGrid;
    if (!grid) return 1;
    const style = getComputedStyle(grid);
    const cols = style.gridTemplateColumns.split(' ').filter(Boolean).length;
    return Math.max(1, cols);
  },

  /* Move the focus ring by a delta within the filtered list, clamping to
     bounds, then move real DOM focus onto the now-focused card. */
  moveFocus(delta) {
    const list = this.filteredCatalog();
    if (!list.length) { this.focusedIndex = -1; return; }
    let i = this.focusedIndex < 0 ? 0 : this.focusedIndex + delta;
    i = Math.max(0, Math.min(list.length - 1, i));
    this.focusedIndex = i;
    this.$nextTick(() => {
      const grid = this.$refs.catalogGrid;
      if (!grid) return;
      const cards = grid.querySelectorAll('[data-testid="express-catalog-card"]');
      if (cards[i]) cards[i].focus();
    });
  },

  /* Keydown handler bound on each card. Returns nothing; mutates focus or
     commits a selection. The template calls preventDefault for the keys we
     own so the page does not also scroll. */
  onCardKey(event, entry) {
    switch (event.key) {
      case 'ArrowRight': this.moveFocus(1); break;
      case 'ArrowLeft': this.moveFocus(-1); break;
      case 'ArrowDown': this.moveFocus(this.gridColumns()); break;
      case 'ArrowUp': this.moveFocus(-this.gridColumns()); break;
      case 'Enter':
      case ' ':
        this.pickCard(entry);
        break;
      default:
        return;  // let other keys (typing into nothing) pass through
    }
  },

  /* QoL #4 — Fire straight from the selected card. Same gate + endpoint as
     the top Fire button (doFire); no new route. */
  fireFromCard(entry, ws) {
    if (entry && entry.name !== this.name) this.pickCard(entry);
    return this.doFire(ws);
  },

  kindChanged() {
    const l = this.list();
    this.name = l.length ? l[0].name : '';
    this.preview = null;
    this.previewErr = null;
    this.focusedIndex = -1;
  },

  /* M36 contract: a primitive is playing iff current_primitive is set. */
  isPlaying(ws) {
    return !!(ws && ws.signals && ws.signals.motor_controller
              && ws.signals.motor_controller.current_primitive);
  },

  async doPreview() {
    if (!this.name) return;
    this.previewBusy = true;
    this.preview = null;
    this.previewErr = null;
    try {
      const r = await _reachyFetch('/express/preview', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          intent: 'acknowledge',   // inert: primitives are explicit
          prosody: this.prosody,
          primitives: [this.name],
          intensity: Number(this.intensity),
        }),
      });
      const b = await r.json();
      if (r.ok && b.ok) this.preview = b;
      else this.previewErr = b.error || ('HTTP ' + r.status);
    } catch (e) {
      this.previewErr = String(e);
    } finally {
      this.previewBusy = false;
    }
  },

  async doFire(ws) {
    if (!this.name || (this.isPlaying(ws) && !this.wsStale)) return;  // belt + braces with :disabled
    this.fireBusy = true;
    this.fireMsg = null;
    this.fireOk = null;
    try {
      const r = await _reachyFetch('/express/' + this.kind + '/' + encodeURIComponent(this.name), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          prosody: this.prosody,
          intensity: Number(this.intensity),
        }),
      });
      const b = await r.json();
      if (r.ok && b.ok) {
        this.fireOk = true;
        this.fireMsg = 'queued ✓';
        setTimeout(() => { this.fireMsg = ''; this.fireOk = null; }, 4000);
      } else {
        this.fireOk = false;
        this.fireMsg = b.error || ('HTTP ' + r.status);
        setTimeout(() => { this.fireMsg = ''; this.fireOk = null; }, 4000);
      }
    } catch (e) {
      this.fireOk = false;
      this.fireMsg = 'failed: ' + e;
      setTimeout(() => { this.fireMsg = ''; this.fireOk = null; }, 4000);
    } finally {
      this.fireBusy = false;
    }
  },
});
