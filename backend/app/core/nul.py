"""One global check: NUL (\\x00) in any text the API receives is a 422 validation error.

Postgres text and JSONB cannot hold NUL, so it would otherwise reach a query and fail as a 500.
Installed once on the app (FastAPI(dependencies=...)), so a new route or schema is covered
without being listed anywhere. Not covered: headers and cookies (the HTTP server refuses NUL)."""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

from fastapi import Request
from fastapi.exceptions import RequestValidationError

MESSAGE = "must not contain NUL bytes"
# Endpoints that report NUL per item instead of failing the whole request (bulk sync rows).
PER_ITEM_ATTR = "nul_checked_per_item"


def nul_paths(value: Any, loc: tuple[str, ...] = ()) -> Iterator[tuple[str, ...]]:
    """Locations of every string, dict key or nested value holding a NUL."""
    if isinstance(value, str):
        if "\x00" in value:
            yield loc
    elif isinstance(value, dict):
        for k, v in value.items():
            if "\x00" in str(k):
                yield (*loc, str(k))
            yield from nul_paths(v, (*loc, str(k)))
    elif isinstance(value, list):
        for i, v in enumerate(value):
            yield from nul_paths(v, (*loc, str(i)))


def has_nul(value: Any) -> bool:
    return next(nul_paths(value), None) is not None


async def refuse_nul(request: Request) -> None:
    found = [("query", k) for k, v in request.query_params.multi_items() if has_nul([k, v])]
    found += [("path", k) for k, v in request.path_params.items() if has_nul(v)]
    ctype = request.headers.get("content-type", "")
    if ctype.startswith(("multipart/form-data", "application/x-www-form-urlencoded")):
        form = await request.form()  # cached: the route reads the same parsed form
        found += [("form", k) for k, v in form.multi_items() if isinstance(v, str) and has_nul(v)]
    elif ctype.startswith("application/json") and not getattr(
        request.scope["route"].endpoint, PER_ITEM_ATTR, False
    ):
        try:
            body = json.loads(await request.body())
        except ValueError:
            body = None  # FastAPI reports the malformed body itself
        found += [("body", *p) for p in nul_paths(body)]
    if found:
        raise RequestValidationError(
            [{"type": "nul_byte", "loc": loc, "msg": MESSAGE, "input": None} for loc in found]
        )
