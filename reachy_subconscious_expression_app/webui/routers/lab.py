"""Experimental ``/lab`` pages — reimagined operator surfaces (prototypes).

Rhythm graduated to production ``/schedule`` (topbar calendar). Lab copies
stay as sandboxes. See ``docs/LAB.md`` for the promotion checklist.
"""
from __future__ import annotations

from fastapi.responses import HTMLResponse
from fastapi import Request

_PAGES = ("index", "deck", "rhythm", "moodpad", "copilot")

# Catalog shown on /lab. status: lab | live-wired | graduated.
EXPERIMENTS = (
    {
        "slug": "deck",
        "title": "Deck",
        "chip": "operate",
        "status": "live-wired",
        "core_route": None,
        "graduates_as": "Candidate for a tile console beside Glance.",
        "blurb": (
            "Mission-control tiles instead of tabs. Drag to arrange your own "
            "console. Some controls POST to the robot (mode, volume, chat, "
            "wake, e-stop); torque / mute / patrol / duck are still simulated."
        ),
    },
    {
        "slug": "rhythm",
        "title": "Rhythm",
        "chip": "configure",
        "status": "graduated",
        "core_route": "/schedule",
        "graduates_as": "Topbar calendar + Modes rail + /schedule.",
        "blurb": (
            "The robot's day as one 24-hour timeline. Sleep / quiet / guard "
            "bands. Graduated: the operator editor is /schedule."
        ),
    },
    {
        "slug": "moodpad",
        "title": "Mood Pad",
        "chip": "express",
        "status": "live-wired",
        "core_route": None,
        "graduates_as": "Candidate for Puppet / Express compose-then-fire.",
        "blurb": (
            "Valence × arousal pad. Preview body language, then fire a real "
            "registry primitive on the robot."
        ),
    },
    {
        "slug": "copilot",
        "title": "Copilot",
        "chip": "configure",
        "status": "live-wired",
        "core_route": None,
        "graduates_as": "Candidate for Settings: natural-language diffs.",
        "blurb": (
            "Configure by asking. Local intent matcher drafts change-cards; "
            "Apply writes the matching FAMILY endpoints."
        ),
    },
)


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
