"""Token-preserving redirects for operator bookmarks under auth enforce.

When ``REACHY_AUTH_MODE=enforce`` and the operator loads ``/?token=…`` or
``/express?token=…``, a hard-coded ``RedirectResponse(url="/glance")`` would
drop the query and leave FAMILY control APIs 401. Preserve ``token`` (and any
other inbound query that does not collide with the target path's query).
"""

from __future__ import annotations

from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from fastapi import Request
from fastapi.responses import RedirectResponse


def redirect_preserving_query(
    request: Request,
    path: str,
    *,
    status_code: int = 307,
) -> RedirectResponse:
    """Redirect to ``path``, merging inbound ``request.query_params``.

    Target path may already include a query (e.g. ``/glance?mode=guard``).
    Existing target keys win over request keys. Always re-attach ``token`` if
    present on the request and not already on the target.
    """
    parts = urlsplit(path)
    target_q = dict(parse_qsl(parts.query, keep_blank_values=True))
    for k, v in request.query_params.multi_items():
        if k not in target_q:
            target_q[k] = v
    # Explicit: never drop token when present on inbound
    tok = request.query_params.get("token")
    if tok and "token" not in target_q:
        target_q["token"] = tok
    new_query = urlencode(list(target_q.items()))
    url = urlunsplit(("", "", parts.path, new_query, parts.fragment))
    return RedirectResponse(url=url, status_code=status_code)
