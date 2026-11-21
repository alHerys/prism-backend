"""What the Akun module hands to the API and to other modules."""

import uuid
from dataclasses import dataclass
from typing import Literal

AccountRole = Literal["MEMBER", "ADMIN"]
SignInErrorCode = Literal[
    "INVALID_CREDENTIALS", "ACCOUNT_INACTIVE", "TOO_MANY_ATTEMPTS"
]
SessionEndCode = Literal["SESSION_EXPIRED", "ACCOUNT_INACTIVE"]


@dataclass(frozen=True)
class Account:
    """An active Akun (data-contracts §20.1). Later modules copy `id` and `name`
    into the actor of a record."""

    id: uuid.UUID
    name: str
    email: str | None
    username: str | None
    role: AccountRole


@dataclass(frozen=True)
class SignedIn:
    account: Account
    # Goes to the cookie only; the database keeps its hash.
    token: str


@dataclass(frozen=True)
class SignInFailed:
    error_code: SignInErrorCode
    retry_after_seconds: int | None = None


@dataclass(frozen=True)
class SessionEnded:
    error_code: SessionEndCode


class AccountAdminError(ValueError):
    """A server command on Akun was refused; the message is shown to the operator."""
