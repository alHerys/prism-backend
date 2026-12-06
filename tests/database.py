"""Test database: a separate PostgreSQL database, migrated once, wiped per test.
A migration test may take it back to an earlier revision and up again.

The URL comes from PRISM_TEST_DATABASE_URL (environment or the backend `.env`).
Its database name must end in `_test`, so a test run can never wipe real data.
"""

import os
import uuid
from collections.abc import Callable, Generator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from dotenv import dotenv_values
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, make_url, text

from app.core.config import Settings
from app.core.database import Base, Database
from app.core.models import import_table_modules

BACKEND_ROOT = Path(__file__).resolve().parents[1]
TEST_URL_VARIABLE = "PRISM_TEST_DATABASE_URL"


def resolve_test_database_url() -> str:
    url = os.environ.get(TEST_URL_VARIABLE) or dotenv_values(BACKEND_ROOT / ".env").get(
        TEST_URL_VARIABLE
    )
    return url or ""


def point_application_at_test_database() -> None:
    """Every Settings() built during tests must reach the test database only."""
    os.environ["PRISM_DATABASE_URL"] = resolve_test_database_url()


def _require_url() -> str:
    url = resolve_test_database_url()
    if not url:
        pytest.fail(
            f"{TEST_URL_VARIABLE} is not set. Start PostgreSQL with "
            "`docker compose up -d db` and copy .env.example to .env.",
            pytrace=False,
        )
    database = make_url(url).database or ""
    if not database.endswith("_test"):
        pytest.fail(f"{TEST_URL_VARIABLE} must name a *_test database.", pytrace=False)
    return url


def _create_database_if_missing(url: str) -> None:
    target = make_url(url)
    server = create_engine(
        target.set(database="postgres"), isolation_level="AUTOCOMMIT"
    )
    try:
        with server.connect() as connection:
            exists = connection.execute(
                text("SELECT 1 FROM pg_database WHERE datname = :name"),
                {"name": target.database},
            ).scalar()
            if not exists:
                connection.execute(text(f'CREATE DATABASE "{target.database}"'))
    finally:
        server.dispose()


def _run_alembic(url: str, run: Callable[[Config], None]) -> None:
    engine = create_engine(url)
    try:
        with engine.begin() as connection:
            config = Config(str(BACKEND_ROOT / "alembic.ini"))
            config.attributes["connection"] = connection
            run(config)
    finally:
        engine.dispose()


def downgrade(url: str, revision: str) -> None:
    """Takes the test database back to `revision`, as an older deploy left it."""
    _run_alembic(url, lambda config: command.downgrade(config, revision))


def upgrade(url: str) -> None:
    """Runs every migration not run yet, as a deploy does."""
    _run_alembic(url, lambda config: command.upgrade(config, "head"))


def migrate_from_scratch(url: str) -> None:
    engine = create_engine(url)
    try:
        with engine.begin() as connection:
            connection.execute(text("DROP SCHEMA public CASCADE"))
            connection.execute(text("CREATE SCHEMA public"))
    finally:
        engine.dispose()
    upgrade(url)


@pytest.fixture(scope="session")
def migrated_database_url() -> str:
    url = _require_url()
    _create_database_if_missing(url)
    migrate_from_scratch(url)
    import_table_modules()
    return url


def wipe(database: Database) -> None:
    tables = [table.name for table in reversed(Base.metadata.sorted_tables)]
    if not tables:
        return
    names = ", ".join(f'"{name}"' for name in tables)
    with database.transaction() as session:
        session.execute(text(f"TRUNCATE {names} RESTART IDENTITY CASCADE"))


@pytest.fixture
def database_settings(migrated_database_url: str, tmp_path: Path) -> Settings:
    return Settings(
        _env_file=None,  # pyright: ignore[reportCallIssue]
        upload_root=tmp_path / "runtime",
    )


@pytest.fixture
def database(database_settings: Settings) -> Generator[Database]:
    """A clean database for one test; every table is emptied afterwards."""
    db = Database(database_settings)
    wipe(db)
    try:
        yield db
    finally:
        wipe(db)
        db.dispose()


@pytest.fixture
def session_for(database: Database):
    """Signs a TestClient in: a synthetic Akun and a live session, straight in the
    test database, with the session cookie on the client. Returns the Akun.

    Use it for tests of other modules; the sign in itself is tested through the
    API in test_accounts.py.
    """
    from app.modules.accounts.application.models import Account
    from app.modules.accounts.infrastructure.tables import AccountRow

    def sign_in(client: TestClient, *, name: str = "Evaluator Uji") -> Account:
        application = client.app
        accounts = application.state.account_service  # pyright: ignore[reportAttributeAccessIssue]
        settings = application.state.settings  # pyright: ignore[reportAttributeAccessIssue]
        email = f"evaluator-{uuid.uuid4().hex[:12]}@contoh.test"
        with application.state.database.transaction() as db:  # pyright: ignore[reportAttributeAccessIssue]
            # Never used to sign in, so no Argon2 hash is needed.
            row = AccountRow(
                name=name, email=email, role="MEMBER", password_hash="!", active=True
            )
            db.add(row)
            db.flush()
            token = accounts.open_session(db, row.id)
            account = Account(row.id, name, email, None, "MEMBER")
        client.cookies.set(settings.session_cookie_name, token)
        return account

    return sign_in
