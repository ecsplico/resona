"""Hub error bodies: ``{"error": "<code>", "message": "<safe text>"}``.

Routes raise :func:`api_error`; :func:`install_error_handlers` renders those
details at the top level instead of FastAPI's ``{"detail": ...}`` wrapper.
Other HTTP errors keep FastAPI's default rendering. A write that finds the database
locked for the whole busy timeout answers 503 ``hub_busy`` with ``Retry-After``: that
write did not happen, so the caller may send the request again.
:func:`validation_message` turns a pydantic ``ValidationError`` into a safe message
naming fields only, never the rejected input.
"""

import logging
import sqlite3

from fastapi import FastAPI, HTTPException, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from sqlalchemy.exc import OperationalError
from starlette.exceptions import HTTPException as StarletteHTTPException

from .schemas import HUB_BUSY

log = logging.getLogger(__name__)

BUSY_RETRY_AFTER_SECONDS = 5


def api_error(status: int, code: str, message: str, headers: dict[str, str] | None = None) -> HTTPException:
    return HTTPException(status_code=status, detail={"error": code, "message": message}, headers=headers)


def validation_message(exc: ValidationError, *, prefix: str = "invalid fields: ", root: str = "body") -> str:
    """``prefix`` plus the sorted, de-duplicated dotted field paths that failed validation."""
    fields = sorted({".".join(str(p) for p in err["loc"]) or root for err in exc.errors()})
    return prefix + ", ".join(fields)


def _is_busy(exc: OperationalError) -> bool:
    """Whether SQLite gave up waiting for another connection's lock ("database is locked")."""
    # The low byte is the primary code; BUSY_SNAPSHOT and BUSY_RECOVERY extend it.
    return getattr(exc.orig, "sqlite_errorcode", 0) & 0xFF == sqlite3.SQLITE_BUSY


def install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(OperationalError)
    async def _render_busy(request: Request, exc: OperationalError):
        if request.scope["type"] != "http" or not _is_busy(exc):
            raise exc
        log.warning("Database locked: %s %s answered 503", request.method, request.url.path)
        return JSONResponse(
            {"error": HUB_BUSY, "message": "the hub's database is busy; try again"},
            status_code=503,
            headers={"Retry-After": str(BUSY_RETRY_AFTER_SECONDS)},
        )

    @app.exception_handler(StarletteHTTPException)
    async def _render(request: Request, exc: StarletteHTTPException):
        detail = exc.detail
        if isinstance(detail, dict) and isinstance(detail.get("error"), str):
            return JSONResponse(
                {"error": detail["error"], "message": str(detail.get("message", ""))},
                status_code=exc.status_code,
                headers=getattr(exc, "headers", None),
            )
        return await http_exception_handler(request, exc)
