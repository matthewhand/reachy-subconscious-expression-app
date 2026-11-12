"""Experimental Lab pages and their route registration."""

from __future__ import annotations

from fastapi.responses import HTMLResponse
from fastapi import Request

from ..lab_catalog import EXPERIMENTS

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
            lab_experiments=EXPERIMENTS,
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
