"""Every request needs a live session, except the few that open one.

Runs as ASGI middleware so a new route is protected without remembering to
add anything, and an upload is refused before its body is read.
"""

from collections.abc import Collection
from typing import Annotated

from anyio import to_thread
from fastapi import Depends, Request
from starlette.requests import cookie_parser
from starlette.responses import JSONResponse

from app.core.config import Settings
from app.core.database import Database

from ..application.models import Account, SessionEnded
from ..application.service import AccountService
from .router import clear_session_cookie

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
SESSION_END_STATUS = {"SESSION_EXPIRED": 401, "ACCOUNT_INACTIVE": 403}


def is_cross_site(headers: dict[str, str], trusted_origins: Collection[str]) -> bool:
    """A state-changing request must come from PRISM's own page.

    Browsers send `Sec-Fetch-Site`; behind the one-address proxy PRISM's page
    is always `same-origin`. Older browsers send only `Origin`, which must then
    be a configured frontend origin. A client with neither is not a browser, so
    a cookie it holds was not lent by a victim's browser.
    """
    fetch_site = headers.get("sec-fetch-site")
    if fetch_site is not None:
        return fetch_site != "same-origin"
    origin = headers.get("origin")
    return origin is not None and origin not in trusted_origins


def _cookie(headers: dict[str, str], name: str) -> str | None:
    # The same parser as `Request.cookies`, which the session routes read.
    return cookie_parser(headers.get("cookie", "")).get(name)


class SessionGuard:
    """Refuses cross-site commands, then requests without a live session.

    `public` lists the (method, path) pairs open without a session.
    """

    def __init__(self, app, *, public: Collection[tuple[str, str]]):
        self.app = app
        self.public = frozenset(public)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        application = scope["app"]
        settings: Settings = application.state.settings
        headers = {
            key.decode("latin-1"): value.decode("latin-1")
            for key, value in scope["headers"]
        }
        method = scope["method"]
        if method not in SAFE_METHODS and is_cross_site(headers, settings.cors_origins):
            response = JSONResponse(
                status_code=403,
                content={
                    "error": {
                        "code": "CROSS_SITE_REQUEST",
                        "message": "The request did not come from PRISM.",
                        "issues": [],
                    }
                },
            )
            return await response(scope, receive, send)
        if method == "OPTIONS" or (method, scope["path"]) in self.public:
            return await self.app(scope, receive, send)

        token = _cookie(headers, settings.session_cookie_name)
        result = await to_thread.run_sync(
            _resolve,
            application.state.database,
            application.state.account_service,
            token,
        )
        if isinstance(result, SessionEnded):
            response = JSONResponse(
                status_code=SESSION_END_STATUS[result.error_code],
                content={"error_code": result.error_code},
            )
            if token:
                clear_session_cookie(response, settings)
            return await response(scope, receive, send)
        scope.setdefault("state", {})["account"] = result
        return await self.app(scope, receive, send)


def _resolve(
    database: Database, accounts: AccountService, token: str | None
) -> Account | SessionEnded:
    if not token:
        return SessionEnded("SESSION_EXPIRED")
    with database.transaction() as db:
        return accounts.resolve(db, token)


def current_account(request: Request) -> Account:
    """The signed in Akun of this request, set by `SessionGuard`."""
    account = getattr(request.state, "account", None)
    if not isinstance(account, Account):
        # Only reachable on a public route, which must not ask for an Akun.
        raise RuntimeError("current_account used on a route open without a session")
    return account


CurrentAccount = Annotated[Account, Depends(current_account)]
