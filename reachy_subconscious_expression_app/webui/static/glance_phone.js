(() => {
  const nav = document.querySelector('.glance-phone-views');
  const scroller = document.querySelector('[data-testid="glance-mode"]');
  if (!nav || !scroller) return;

  const buttons = [...nav.querySelectorAll('[data-glance-view]')];
  const panes = buttons.map((button) => document.getElementById(button.getAttribute('aria-controls')));

  function syncSelection() {
    if (!nav.offsetWidth) return;
    const active = Math.round(scroller.scrollLeft / scroller.clientWidth);
    buttons.forEach((button, index) => {
      if (index === active) button.setAttribute('aria-current', 'true');
      else button.removeAttribute('aria-current');
    });
  }

  buttons.forEach((button, index) => {
    button.addEventListener('click', () => {
      const scrollerLeft = scroller.getBoundingClientRect().left;
      const paneLeft = panes[index].getBoundingClientRect().left;
      const reduce = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
      scroller.scrollTo({ left: scroller.scrollLeft + paneLeft - scrollerLeft,
                          behavior: reduce ? 'auto' : 'smooth' });
    });
  });
  scroller.addEventListener('scroll', syncSelection, { passive: true });
  window.addEventListener('resize', syncSelection);
})();
