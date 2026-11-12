// M94 — top-bar latest-capture thumbnail (Alpine component factory).
//
// Loaded by base.html ONLY while the `topbar_thumb` registry toggle is on
// (server-side {% if %} gate), so a disabled thumbnail costs zero network.
//
// READ-ONLY data sources, all existing contracts:
//   GET /guard/latest_capture?prefer_detection={0|1}
//       metadata for the frame to show — newest capture, or (prefer=1, the
//       `topbar_thumb_prefer_cv` registry toggle) the newest capture with an
//       M86 CV detection, falling back to plain newest. 204 when the gallery
//       is empty — the component hides itself and keeps only this cheap poll.
//   GET /guard/gallery/image/{id}
//       the actual JPEG bytes (the <img> src comes back as `url`).
//
// Privacy: the poll target enforces the SAME gating as /guard/gallery — any
// refusal (401/403/404) simply hides the thumbnail; nothing is retried
// harder and no other endpoint is contacted.
(function () {
  "use strict";

  // Gentle cadence — spec floor is 10 s; captures arrive on patrol look-steps
  // (multi-second), so 15 s keeps the thumbnail fresh without chatter.
  var POLL_MS = 15000;

  function topbarThumb(preferCv) {
    return {
      cap: null,      // latest /guard/latest_capture body, or null (hidden)
      _timer: null,

      init() {
        this.refresh();
        this._timer = setInterval(() => this.refresh(), POLL_MS);
        // Alpine v3: clean up poll on element destroy
        if (this.$el) {
          this.$el.addEventListener("alpine:destroy", () => this.destroy());
        }
      },
      destroy() {
        if (this._timer) { clearInterval(this._timer); this._timer = null; }
      },

      _url(p) {
        try {
          var u = new URL(p, location.origin);
          var t = new URLSearchParams(location.search).get("token");
          if (t && !u.searchParams.has("token")) u.searchParams.set("token", t);
          return u.toString();
        } catch (e) { return p; }
      },

      guardHref() {
        return this._url("/glance?mode=guard");
      },

      async refresh() {
        try {
          var r = await fetch(this._url(
            "/guard/latest_capture?prefer_detection=" + (preferCv ? 1 : 0)));
          if (r.status === 204 || !r.ok) { this.cap = null; return; }  // empty or refused -> hide
          var b = await r.json();
          // FAMILY image route needs ?token= under auth enforce.
          if (b && b.ok && b.url) b.url = this._url(b.url);
          this.cap = (b && b.ok) ? b : null;
        } catch (e) {
          this.cap = null;
        }
      },

      // Tooltip: when it was captured + what (if anything) CV identified.
      thumbTitle() {
        if (!this.cap) { return ""; }
        var when = new Date((this.cap.ts || 0) * 1000).toLocaleString();
        var det = (this.cap.detections && this.cap.detections.length)
          ? "detected: " + this.cap.detections.join(", ")
          : "no detections";
        return "Guard capture " + when + " · " + det +
               " · click to open Guard";
      },
    };
  }

  window.topbarThumb = topbarThumb;
})();
