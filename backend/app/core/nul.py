"""One global check: NUL (\\x00) in any text the API receives is a 422 validation error.

Postgres text and JSONB cannot hold NUL, so it would otherwise reach a query and fail as a 500.
Installed once on the app (FastAPI(dependencies=...)), so a new route or schema is covered
without being listed anywhere. Not covered: headers and cookies (the HTTP server refuses NUL)."""

from __future__ import annotations

import json
from collections.abc import Iterator
from itertools import islice
from typing import Any

from fastapi import Request, params
from fastapi.exceptions import RequestValidationError

MESSAGE = "must not contain NUL bytes"
# Each location can be as long as the body is deep, so only the first few are reported.
MAX_REPORTED = 20
# Endpoints that report NUL per item instead of failing the whole request (bulk sync rows).
PER_ITEM_ATTR = "nul_checked_per_item"


def nul_paths(value: Any, loc: tuple[str, ...] = ()) -> Iterator[tuple[str, ...]]:
    """Locations of every string, dict key or nested value holding a NUL. Iterative, so a deeply
    nested value cannot hit the recursion limit. One shared path, copied only on a hit, so memory
    follows the depth and not depth x width."""
    keys: list[Any] = []  # the key each open container was entered by (None for the root)
    stack: list[Iterator[tuple[Any, Any]]] = [iter([(None, value)])]

    def path(k: Any) -> tuple[str, ...]:
        return (*loc, *map(str, [*keys, k][1:]))

    while stack:
        for k, v in stack[-1]:
            if isinstance(k, str) and "\x00" in k:
                yield path(k)
            if isinstance(v, str):
                if "\x00" in v:
                    yield path(k)
            elif isinstance(v, dict | list):
                keys.append(k)
                stack.append(iter(v.items()) if isinstance(v, dict) else enumerate(v))
                break  # descend; this iterator resumes where it stopped
        else:
            stack.pop()
            del keys[-1:]


def has_nul(value: Any) -> bool:
    return next(nul_paths(value), None) is not None


async def refuse_nul(request: Request) -> None:
    found = [("query", k) for k, v in request.query_params.multi_items() if has_nul([k, v])]
    found += [("path", k) for k, v in request.path_params.items() if has_nul(v)]
    route = request.scope["route"]
    field = getattr(route, "body_field", None)  # None: the route reads no body
    if field is not None and isinstance(field.field_info, params.Form):
        # Exactly when FastAPI parses a form, whatever the content type says.
        form = await request.form()  # cached: the route reads the same parsed form
        found += [("form", k) for k, v in form.multi_items() if isinstance(v, str) and has_nul(v)]
    elif field is not None and not getattr(route.endpoint, PER_ITEM_ATTR, False):
        try:
            body = json.loads(await request.body() or b"null")  # FastAPI's own parse, any type
        except ValueError:
            body = None  # FastAPI reports the malformed body itself
        except RecursionError:
            raise RequestValidationError(
                [{"type": "too_deep", "loc": ("body",), "msg": "nested too deeply", "input": None}]
            ) from None
        found += [("body", *p) for p in islice(nul_paths(body), MAX_REPORTED)]
    if found:
        raise RequestValidationError(
            [{"type": "nul_byte", "loc": loc, "msg": MESSAGE, "input": None} for loc in found]
        )
