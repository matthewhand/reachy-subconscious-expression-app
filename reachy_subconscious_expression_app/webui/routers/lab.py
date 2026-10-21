"""Experimental ``/lab`` pages — reimagined operator surfaces (prototypes).

Most pages are simulated-data explorations. Rhythm can apply night volume
via ``POST /night_volume``. Copilot writes the keys in ``COPILOT_WIRED``
and refuses the rest (issue #38).
Pages are standalone (own CSS/JS, no production chrome) and deliberately
absent from the nav; they are reached by URL. See ``templates/lab/``.
"""
from __future__ import annotations

from fastapi.responses import HTMLResponse
from fastapi import Request

_PAGES = ("index", "deck", "rhythm", "moodpad", "copilot")


def register(app) -> None:
    from .. import server as S

    _render = S._render
    _FAMILY = S._FAMILY

    def _lab(request: Request, slug: str) -> HTMLResponse:
        return _render(
            request, f"lab/{slug}",
            page=f"lab/{slug}", page_label=f"Lab · {slug.title()}",
            in_settings=False,
        )

    for slug in _PAGES:
        path = "/lab" if slug == "index" else f"/lab/{slug}"

        def _make(s: str):
            async def _view(request: Request) -> HTMLResponse:
                return _lab(request, s)
            return _view

        app.get(path, response_class=HTMLResponse, tags=["webui"],
                dependencies=_FAMILY, include_in_schema=False)(
            _make(slug))
