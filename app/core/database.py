"""PostgreSQL connection and transaction sessions shared by every module.

Modules declare their tables on `Base` and receive a `Session` per request
through `get_session`. One request is one transaction: it commits when the
handler returns and rolls back when it raises, so partial writes never stay.
"""

from collections.abc import Generator
from contextlib import contextmanager
from typing import Annotated

from fastapi import Depends, Request
from sqlalchemy import Engine, MetaData, create_engine, text
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.core.config import Settings

# Stable constraint names keep Alembic autogenerate diffs reviewable.
NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


class DatabaseNotConfigured(RuntimeError):
    def __init__(self) -> None:
        super().__init__("PRISM_DATABASE_URL is not set")


def build_engine(settings: Settings) -> Engine:
    url = settings.database_url.get_secret_value()
    if not url:
        raise DatabaseNotConfigured()
    return create_engine(
        url,
        pool_size=settings.database_pool_size,
        pool_pre_ping=True,
        # Bound parameters may hold bid amounts; never put them in errors/logs.
        hide_parameters=True,
        connect_args={
            "connect_timeout": settings.database_connect_timeout_seconds,
            "options": "-c timezone=UTC",
        },
    )


class Database:
    """Owns the engine; the engine connects lazily on first use."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._engine: Engine | None = None
        self._sessions: sessionmaker[Session] | None = None

    @property
    def engine(self) -> Engine:
        if self._engine is None:
            self._engine = build_engine(self._settings)
        return self._engine

    @property
    def sessions(self) -> sessionmaker[Session]:
        if self._sessions is None:
            self._sessions = sessionmaker(self.engine, expire_on_commit=False)
        return self._sessions

    @contextmanager
    def transaction(self) -> Generator[Session]:
        """Commit on success, roll back on any exception."""
        with self.sessions.begin() as session:
            yield session

    def is_available(self) -> bool:
        try:
            with self.engine.connect() as connection:
                connection.execute(text("SELECT 1"))
        except Exception:
            return False
        return True

    def dispose(self) -> None:
        if self._engine is not None:
            self._engine.dispose()


def get_database(request: Request) -> Database:
    return request.app.state.database


def get_session(request: Request) -> Generator[Session]:
    """FastAPI dependency: one transaction per request."""
    with get_database(request).transaction() as session:
        yield session


# scope="function" commits before the response is sent, so a failed commit can
# never be reported to the client as a success.
SessionDep = Annotated[Session, Depends(get_session, scope="function")]
