"""Signing in, the session behind the cookie, and the server commands on Akun."""

import hashlib
import math
import re
import secrets
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from sqlalchemy import or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from ..infrastructure.passwords import Passwords
from ..infrastructure.tables import AccountRow, AccountSessionRow, SignInAttemptRow
from .models import (
    Account,
    AccountAdminError,
    AccountRole,
    SessionEnded,
    SignedIn,
    SignInFailed,
)

MIN_PASSWORD_LENGTH = 12
MAX_PASSWORD_LENGTH = 1024
EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
# Words may be separated by one space, so a username can read like a name.
USERNAME = re.compile(r"^(?=.{3,64}$)[a-z0-9._-]+( [a-z0-9._-]+)*$")


def normalize_identifier(identifier: str) -> str:
    """Emails and usernames compare without case; surrounding spaces are ignored."""
    return identifier.strip().lower()


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _account(row: AccountRow) -> Account:
    return Account(
        id=row.id,
        name=row.name,
        email=row.email,
        username=row.username,
        role=row.role,  # pyright: ignore[reportArgumentType]
    )


class AccountService:
    def __init__(
        self,
        passwords: Passwords | None = None,
        *,
        session_ttl: timedelta = timedelta(hours=8),
        attempt_limit: int = 5,
        lockout: timedelta = timedelta(minutes=15),
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.passwords = passwords or Passwords()
        self.session_ttl = session_ttl
        self.attempt_limit = attempt_limit
        self.lockout = lockout
        self.clock = clock

    # --- sign in ----------------------------------------------------------

    def sign_in(
        self, db: Session, identifier: str, password: str
    ) -> SignedIn | SignInFailed:
        normalized = normalize_identifier(identifier)
        now = self.clock()
        attempt = self._attempt(db, _digest(normalized))
        if attempt.locked_until is not None and attempt.locked_until > now:
            return self._too_many(attempt.locked_until, now)

        row = self._find(db, normalized)
        valid = self.passwords.verify(row.password_hash if row else None, password)
        if row is None or not valid:
            return self._record_failure(attempt, now)

        db.delete(attempt)
        if not row.active:
            return SignInFailed("ACCOUNT_INACTIVE")
        if self.passwords.needs_rehash(row.password_hash):
            row.password_hash = self.passwords.hash(password)
        return SignedIn(_account(row), self.open_session(db, row.id))

    def open_session(self, db: Session, account_id: uuid.UUID) -> str:
        """Starts a session and returns its token, which only the cookie holds."""
        token = secrets.token_urlsafe(32)
        now = self.clock()
        db.add(
            AccountSessionRow(
                account_id=account_id,
                token_hash=_digest(token),
                created_at=now,
                expires_at=now + self.session_ttl,
            )
        )
        return token

    def _attempt(self, db: Session, key: str) -> SignInAttemptRow:
        # The row lock makes parallel tries on one identifier count one by one.
        db.execute(
            insert(SignInAttemptRow)
            .values(identifier_hash=key, failures=0)
            .on_conflict_do_nothing()
        )
        return db.execute(
            select(SignInAttemptRow)
            .where(SignInAttemptRow.identifier_hash == key)
            .with_for_update()
        ).scalar_one()

    def _record_failure(self, attempt: SignInAttemptRow, now: datetime) -> SignInFailed:
        stale = attempt.last_failure_at is None or (
            attempt.last_failure_at <= now - self.lockout
        )
        lock_over = attempt.locked_until is not None and attempt.locked_until <= now
        attempt.failures = 1 if stale or lock_over else attempt.failures + 1
        attempt.last_failure_at = now
        attempt.locked_until = None
        if attempt.failures >= self.attempt_limit:
            attempt.locked_until = now + self.lockout
            return self._too_many(attempt.locked_until, now)
        return SignInFailed("INVALID_CREDENTIALS")

    @staticmethod
    def _too_many(locked_until: datetime, now: datetime) -> SignInFailed:
        wait = math.ceil((locked_until - now).total_seconds())
        return SignInFailed("TOO_MANY_ATTEMPTS", max(1, wait))

    @staticmethod
    def _find(db: Session, normalized: str) -> AccountRow | None:
        if not normalized:
            return None
        return db.execute(
            select(AccountRow).where(
                or_(AccountRow.email == normalized, AccountRow.username == normalized)
            )
        ).scalar_one_or_none()

    # --- the session behind a cookie -------------------------------------

    def resolve(self, db: Session, token: str | None) -> Account | SessionEnded:
        """The Akun of a request. An inactive Akun ends the session it used."""
        if not token:
            return SessionEnded("SESSION_EXPIRED")
        found = db.execute(
            select(AccountSessionRow, AccountRow)
            .join(AccountRow, AccountRow.id == AccountSessionRow.account_id)
            .where(AccountSessionRow.token_hash == _digest(token))
        ).first()
        if found is None:
            return SessionEnded("SESSION_EXPIRED")
        session, row = found
        now = self.clock()
        if not row.active:
            if session.ended_at is None:
                session.ended_at = now
            return SessionEnded("ACCOUNT_INACTIVE")
        if session.ended_at is not None or session.expires_at <= now:
            return SessionEnded("SESSION_EXPIRED")
        return _account(row)

    def sign_out(self, db: Session, token: str | None) -> None:
        if token:
            db.execute(
                update(AccountSessionRow)
                .where(
                    AccountSessionRow.token_hash == _digest(token),
                    AccountSessionRow.ended_at.is_(None),
                )
                .values(ended_at=self.clock())
            )

    # --- server commands --------------------------------------------------

    def create(
        self, db: Session, *, name: str, role: AccountRole, identity: str, password: str
    ) -> Account:
        name = name.strip()
        if not name or len(name) > 200:
            raise AccountAdminError("Nama wajib diisi (paling panjang 200 karakter).")
        normalized = normalize_identifier(identity)
        if role == "MEMBER" and not (
            EMAIL.match(normalized) and len(normalized) <= 320
        ):
            raise AccountAdminError("Email anggota tidak valid.")
        if role == "ADMIN" and not USERNAME.match(normalized):
            raise AccountAdminError(
                "Username Admin PRISM: 3–64 karakter; huruf, angka, titik, -, _ "
                "atau satu spasi di antara kata."
            )
        if self._find(db, normalized) is not None:
            raise AccountAdminError("Email atau username itu sudah dipakai Akun lain.")
        self._check_password(password)
        row = AccountRow(
            name=name,
            email=normalized if role == "MEMBER" else None,
            username=normalized if role == "ADMIN" else None,
            role=role,
            password_hash=self.passwords.hash(password),
            active=True,
        )
        db.add(row)
        db.flush()
        return _account(row)

    def set_active(self, db: Session, identifier: str, active: bool) -> Account:
        row = self._require(db, identifier)
        row.active = active
        if not active:
            self._end_sessions(db, row)
        return _account(row)

    def set_password(self, db: Session, identifier: str, password: str) -> Account:
        self._check_password(password)
        row = self._require(db, identifier)
        row.password_hash = self.passwords.hash(password)
        # Whoever knew the old password is signed out.
        self._end_sessions(db, row)
        return _account(row)

    def list(self, db: Session) -> list[tuple[Account, bool]]:
        rows = db.execute(select(AccountRow).order_by(AccountRow.created_at)).scalars()
        return [(_account(row), row.active) for row in rows]

    def get(self, db: Session, identifier: str) -> Account:
        """The Akun with this email or username, active or not."""
        return _account(self._require(db, identifier))

    def _require(self, db: Session, identifier: str) -> AccountRow:
        row = self._find(db, normalize_identifier(identifier))
        if row is None:
            raise AccountAdminError("Akun dengan email atau username itu tidak ada.")
        return row

    def _end_sessions(self, db: Session, row: AccountRow) -> None:
        db.execute(
            update(AccountSessionRow)
            .where(
                AccountSessionRow.account_id == row.id,
                AccountSessionRow.ended_at.is_(None),
            )
            .values(ended_at=self.clock())
        )

    @staticmethod
    def _check_password(password: str) -> None:
        if len(password) < MIN_PASSWORD_LENGTH:
            raise AccountAdminError(
                f"Password paling sedikit {MIN_PASSWORD_LENGTH} karakter."
            )
        if len(password) > MAX_PASSWORD_LENGTH:
            raise AccountAdminError("Password terlalu panjang.")
