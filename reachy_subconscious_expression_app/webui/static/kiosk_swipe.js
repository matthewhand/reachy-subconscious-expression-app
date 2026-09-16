/* Phone kiosk: swipe between camera / modes / audio instead of edge-expand toggles. */
(function () {
  var NAMES = ["camera", "modes", "audio"];

  function isPhone() {
    return document.documentElement.getAttribute("data-viewport") === "phone";
  }
  function shell() {
    return document.querySelector(".mode-shell--stage[data-testid='glance-mode']")
      || document.querySelector(".mode-shell--stage");
  }
  function pageEls(s) {
    return [
      s.querySelector("[data-testid='glance-stage']"),
      s.querySelector("[data-testid='mode-card']"),
      s.querySelector("[data-testid='sensor-strip']"),
    ];
  }
  function setCurrent(i) {
    document.querySelectorAll("[data-swipe-page]").forEach(function (btn) {
      var name = btn.getAttribute("data-swipe-page");
      var idx = NAMES.indexOf(name);
      btn.setAttribute("aria-current", idx === i ? "true" : "false");
    });
  }
  function onScroll() {
    if (!isPhone()) return;
    var s = shell();
    if (!s) return;
    var w = s.clientWidth || 1;
    setCurrent(Math.max(0, Math.min(NAMES.length - 1, Math.round(s.scrollLeft / w))));
  }
  function go(name) {
    var s = shell();
    if (!s) return;
    var idx = NAMES.indexOf(name);
    var el = pageEls(s)[idx];
    if (!el) return;
    var sr = s.getBoundingClientRect();
    var er = el.getBoundingClientRect();
    var left = s.scrollLeft + (er.left - sr.left);
    if (typeof s.scrollTo === "function") s.scrollTo({ left: left, behavior: "smooth" });
    else s.scrollLeft = left;
    setCurrent(idx);
  }
  function bind() {
    var s = shell();
    if (s && !s._kioskSwipeBound) {
      s.addEventListener("scroll", onScroll, { passive: true });
      s._kioskSwipeBound = true;
    }
    onScroll();
  }
  document.addEventListener("click", function (ev) {
    var btn = ev.target && ev.target.closest && ev.target.closest("[data-swipe-page]");
    if (!btn) return;
    ev.preventDefault();
    go(btn.getAttribute("data-swipe-page"));
  });
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", bind, { once: true });
  } else {
    bind();
  }
  window.addEventListener("resize", function () {
    if (isPhone()) onScroll();
  });
})();
