"""Companion and Workbench are independently addressable views of one WebUI."""

from __future__ import annotations

from fastapi import Request
from fastapi.responses import HTMLResponse, RedirectResponse

from .. import auth
from ..redirects import redirect_preserving_query


PAGES = {
    "/companion": ("talk", "watch", "rest", "direct", "activity", "routines"),
    "/workbench/studio": ("voices", "personas", "expressions", "poses", "prompts", "audio", "intros"),
    "/workbench/operations": ("voice", "services", "events", "settings", "tools", "security", "lab"),
}


def register(app) -> None:
    from .. import server as S

    @app.get("/workbench", tags=["webui"], dependencies=S._FAMILY)
    async def workbench(request: Request) -> RedirectResponse:
        return redirect_preserving_query(request, "/workbench/operations")

    def add_page(path: str, app_id: str, section: str) -> None:
        # Template and section names are fixed at registration, never taken
        # from query parameters, route wildcards or a user-supplied filename.
        async def page(request: Request) -> HTMLResponse:
            admin = auth._current_mode() == "off" or auth._check_auth(request, "admin")[0]
            return S.TEMPLATES.TemplateResponse(
                request, "split/shell.html",
                {"app_id": app_id, "section": section, "is_admin": admin},
                headers={"Cache-Control": "private, no-store",
                         "Referrer-Policy": "no-referrer",
                         "Permissions-Policy": "camera=(), microphone=()"},
            )

        app.add_api_route(
            path, page, methods=["GET"], response_class=HTMLResponse,
            name=f"{app_id}_{section}", dependencies=S._FAMILY, tags=["webui"],
        )

    for prefix, sections in PAGES.items():
        name = prefix.rsplit("/", 1)[-1]
        add_page(prefix, name, "home")
        for section in sections:
            add_page(f"{prefix}/{section}", name, section)
