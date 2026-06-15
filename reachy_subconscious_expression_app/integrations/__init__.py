"""M95 — generic integrations framework + the first integration (Slack).

An *integration* is an outbound bridge from the live conversation pipeline to
some external service. The categorisation ring (``live_contracts``) is the
event source; each enabled integration's :meth:`Integration.on_event` is called
once per NEW categorised utterance by the :class:`IntegrationDispatcher` daemon
(started by the network-capable WebUI process).

The framework is deliberately small so future integrations slot in with ZERO
tab changes:

  * :mod:`base` — the :class:`Integration` ABC every integration implements
    (``key``/``display_name``/``is_configured``/``is_enabled``/``set_enabled``/
    ``status``/``on_event``).
  * :mod:`registry` — lists every registered integration so the WebUI renders
    the tab generically.
  * :mod:`dispatcher` — the debounced daemon poller that tails the ring and
    fans events out to the enabled integrations.
  * :mod:`slack` — the first integration (categorisation → Slack channel post).

Contract for every integration: ``on_event`` is **best-effort** and MUST NOT
raise into the dispatcher — the poller wraps each call in try/except as a
belt-and-braces, but integrations swallow their own failures and log.
"""

from __future__ import annotations

from .base import Integration

__all__ = ["Integration"]
