"""Prevent unexpected exceptions from exposing payloads through HTTP/server logs."""

import logging

from starlette.responses import JSONResponse

logger = logging.getLogger(__name__)


class SafeResponseAbort(Exception):
    """Fresh constant exception; the private original chain is suppressed."""

    def __init__(self):
        super().__init__("The HTTP response was aborted.")


class UnexpectedErrorBoundary:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        started = False

        async def tracked_send(message):
            nonlocal started
            # A failing send may already have transmitted bytes; never retry start.
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, receive, tracked_send)
        except Exception:
            logger.error("UNEXPECTED_HTTP_FAILURE")
            if started:
                raise SafeResponseAbort() from None
            response = JSONResponse(
                status_code=500,
                content={
                    "error": {
                        "code": "INTERNAL_ERROR",
                        "message": "The request could not be completed.",
                        "issues": [],
                    }
                },
            )
            try:
                await response(scope, receive, tracked_send)
            except Exception:
                raise SafeResponseAbort() from None
