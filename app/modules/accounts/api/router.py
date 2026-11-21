"""Sign in, current session, and sign out (data-contracts §20)."""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from app.core.config import Settings
from app.core.database import SessionDep
from app.core.errors import ErrorResponse

from ..application.models import Account, SignedIn, SignInErrorCode
from ..application.service import AccountService

router = APIRouter(tags=["akun"], responses={422: {"model": ErrorResponse}})

SIGN_IN_PATH = "/sign-in"
SESSION_PATH = "/session"
SIGN_OUT_PATH = "/sign-out"


class SignInRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    identifier: str = Field(max_length=320)
    password: str = Field(max_length=1024)


class AccountOut(BaseModel):
    id: str
    name: str
    email: str | None
    username: str | None
    role: Literal["MEMBER", "ADMIN"]


class SignedInAnswer(BaseModel):
    status: Literal["SIGNED_IN"]
    account: AccountOut


class SignInFailedAnswer(BaseModel):
    status: Literal["FAILED"]
    error_code: SignInErrorCode
    retry_after_seconds: int | None = Field(
        default=None, description="Only with TOO_MANY_ATTEMPTS."
    )


class SignedOutAnswer(BaseModel):
    status: Literal["SIGNED_OUT"]


def account_json(account: Account) -> dict:
    return {
        "id": str(account.id),
        "name": account.name,
        "email": account.email,
        "username": account.username,
        "role": account.role,
    }


def get_accounts(request: Request) -> AccountService:
    return request.app.state.account_service


def get_settings(request: Request) -> Settings:
    return request.app.state.settings


Accounts = Annotated[AccountService, Depends(get_accounts)]
SettingsDep = Annotated[Settings, Depends(get_settings)]


def set_session_cookie(response: Response, settings: Settings, token: str) -> None:
    response.set_cookie(
        settings.session_cookie_name,
        token,
        max_age=settings.session_ttl_hours * 3600,
        path="/api",
        secure=settings.session_cookie_secure,
        httponly=True,
        samesite=settings.session_cookie_samesite,
    )


def clear_session_cookie(response: Response, settings: Settings) -> None:
    response.delete_cookie(
        settings.session_cookie_name,
        path="/api",
        secure=settings.session_cookie_secure,
        httponly=True,
        samesite=settings.session_cookie_samesite,
    )


def session_token(request: Request) -> str | None:
    return request.cookies.get(request.app.state.settings.session_cookie_name)


@router.post(
    SIGN_IN_PATH,
    response_model=SignedInAnswer | SignInFailedAnswer,
    response_model_exclude_unset=True,
)
def sign_in(
    body: SignInRequest,
    response: Response,
    db: SessionDep,
    accounts: Accounts,
    settings: SettingsDep,
) -> dict:
    # A refused sign in is an answer of this command (§20.2), not an HTTP error,
    # so it never reads as a session that ended.
    result = accounts.sign_in(db, body.identifier, body.password)
    if isinstance(result, SignedIn):
        set_session_cookie(response, settings, result.token)
        return {"status": "SIGNED_IN", "account": account_json(result.account)}
    answer: dict = {"status": "FAILED", "error_code": result.error_code}
    if result.retry_after_seconds is not None:
        answer["retry_after_seconds"] = result.retry_after_seconds
    return answer


@router.get(SESSION_PATH, response_model=SignedInAnswer | SignedOutAnswer)
def current_session(
    request: Request,
    response: Response,
    db: SessionDep,
    accounts: Accounts,
    settings: SettingsDep,
) -> dict:
    token = session_token(request)
    result = accounts.resolve(db, token)
    if isinstance(result, Account):
        return {"status": "SIGNED_IN", "account": account_json(result)}
    if token:
        clear_session_cookie(response, settings)
    return {"status": "SIGNED_OUT"}


@router.post(SIGN_OUT_PATH, response_model=SignedOutAnswer)
def sign_out(
    request: Request,
    response: Response,
    db: SessionDep,
    accounts: Accounts,
    settings: SettingsDep,
) -> dict:
    accounts.sign_out(db, session_token(request))
    clear_session_cookie(response, settings)
    return {"status": "SIGNED_OUT"}
