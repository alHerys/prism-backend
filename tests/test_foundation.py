"""Server foundation: settings, PostgreSQL sessions, migrations and the /api surface."""

import logging
from pathlib import Path

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.core.config import Settings
from app.core.database import Base, Database, DatabaseNotConfigured, SessionDep
from app.main import create_app

SENTINEL = "987654321.12"  # stands in for a bid amount


def settings(tmp_path: Path, **values) -> Settings:
    return Settings(
        _env_file=None,  # pyright: ignore[reportCallIssue]
        upload_root=tmp_path / "runtime",
        **values,
    )


@pytest.fixture
def probe_table(database: Database):
    with database.transaction() as session:
        session.execute(
            text("CREATE TABLE probe (id int PRIMARY KEY, amount numeric NOT NULL)")
        )
    try:
        yield
    finally:
        with database.transaction() as session:
            session.execute(text("DROP TABLE probe"))


def probe_rows(database: Database) -> list[tuple]:
    with database.transaction() as session:
        return [tuple(row) for row in session.execute(text("SELECT * FROM probe"))]


# --- settings -------------------------------------------------------------


def test_settings_come_from_environment(monkeypatch):
    monkeypatch.setenv(
        "PRISM_DATABASE_URL", "postgresql+psycopg://u:p@db.internal:5432/prism"
    )
    monkeypatch.setenv("PRISM_STORAGE_BACKEND", "s3")
    monkeypatch.setenv("PRISM_S3_BUCKET", "prism-files")
    monkeypatch.setenv("PRISM_CORS_ORIGINS", '["https://prism.example.test"]')
    monkeypatch.setenv("PRISM_SESSION_COOKIE_SECURE", "false")
    monkeypatch.setenv("PRISM_SESSION_TTL_HOURS", "4")
    configured = Settings(_env_file=None)  # pyright: ignore[reportCallIssue]
    assert configured.database_url.get_secret_value().endswith("db.internal:5432/prism")
    assert configured.storage_backend == "s3"
    assert configured.s3_bucket == "prism-files"
    assert configured.cors_origins == ["https://prism.example.test"]
    assert configured.session_cookie_secure is False
    assert configured.session_ttl_hours == 4
    # The database password never appears when settings are printed.
    assert ":p@" not in repr(configured) and ":p@" not in str(configured)


def test_secure_defaults(monkeypatch):
    for name in ("PRISM_SESSION_COOKIE_SECURE", "PRISM_STORAGE_BACKEND"):
        monkeypatch.delenv(name, raising=False)
    configured = Settings(_env_file=None)  # pyright: ignore[reportCallIssue]
    assert configured.session_cookie_secure is True
    assert configured.session_cookie_samesite == "lax"
    assert configured.session_ttl_hours == 8
    assert configured.storage_backend == "local"


def test_s3_storage_requires_a_bucket(tmp_path):
    with pytest.raises(ValidationError, match="s3_bucket is required"):
        settings(tmp_path, storage_backend="s3")


def test_database_url_must_be_postgresql(tmp_path):
    with pytest.raises(ValidationError, match="must be a PostgreSQL URL"):
        settings(tmp_path, database_url="sqlite:///prism.db")


@pytest.mark.parametrize("scheme", ["postgres", "postgresql", "postgresql+psycopg"])
def test_provider_database_urls_use_psycopg(tmp_path, scheme):
    configured = settings(tmp_path, database_url=f"{scheme}://u:p@host:5432/prism")
    assert configured.database_url.get_secret_value() == (
        "postgresql+psycopg://u:p@host:5432/prism"
    )


def test_missing_database_url_is_reported(tmp_path):
    database = Database(settings(tmp_path, database_url=""))
    with pytest.raises(DatabaseNotConfigured):
        _ = database.engine
    assert database.is_available() is False


# --- /api surface ---------------------------------------------------------


def test_every_route_is_under_api(database, tmp_path, session_for):
    application = create_app(settings(tmp_path), database=database)
    paths = list(application.openapi()["paths"])
    assert paths and all(path.startswith("/api/") for path in paths), paths
    with TestClient(application) as client:
        session_for(client)
        assert client.get("/health").status_code == 404
    documented = create_app(
        settings(tmp_path, api_docs_enabled=True), database=database
    )
    with TestClient(documented) as client:
        assert client.get("/api/openapi.json").status_code == 200
        assert client.get("/api/docs").status_code == 200


def test_health_reports_database_unavailable(tmp_path):
    unreachable = settings(
        tmp_path,
        database_url="postgresql+psycopg://prism:unused@127.0.0.1:9/prism",
        database_connect_timeout_seconds=1,
    )
    application = create_app(unreachable)
    with TestClient(application) as client:
        response = client.get("/api/health")
    assert response.status_code == 503
    assert response.json() == {"status": "unavailable", "database": "unavailable"}


def test_health_without_configured_database_is_unavailable(tmp_path):
    with TestClient(create_app(settings(tmp_path, database_url=""))) as client:
        assert client.get("/api/health").status_code == 503


# --- transactions ---------------------------------------------------------


def test_transaction_commits_on_success_and_rolls_back_on_error(database, probe_table):
    with database.transaction() as session:
        session.execute(text("INSERT INTO probe VALUES (1, 10.50)"))
    with pytest.raises(RuntimeError):
        with database.transaction() as session:
            session.execute(text("INSERT INTO probe VALUES (2, 20)"))
            raise RuntimeError("abort")
    rows = probe_rows(database)
    assert [row[0] for row in rows] == [1]
    assert str(rows[0][1]) == "10.50"


def test_request_is_one_transaction(database, probe_table, tmp_path, session_for):
    application = create_app(settings(tmp_path), database=database)

    @application.post("/api/probe/{key}")
    def write(key: int, session: SessionDep, fail: bool = False) -> dict:
        session.execute(text("INSERT INTO probe VALUES (:key, 1)"), {"key": key})
        if fail:
            raise RuntimeError("handler failed after writing")
        return {"written": key}

    with TestClient(application, raise_server_exceptions=False) as client:
        session_for(client)
        assert client.post("/api/probe/1").status_code == 200
        assert client.post("/api/probe/2?fail=true").status_code == 500
        # A failing commit (duplicate key) is an error, never a success.
        assert client.post("/api/probe/1").status_code == 500
    assert [row[0] for row in probe_rows(database)] == [1]


def test_database_errors_hide_bound_values(
    database, probe_table, tmp_path, caplog, session_for
):
    with pytest.raises(SQLAlchemyError) as raised:
        with database.transaction() as session:
            session.execute(
                text("INSERT INTO probe VALUES (:id, :amount)"),
                {"id": 1, "amount": f"not-a-number {SENTINEL}"},
            )
    # Bound parameters are hidden. PostgreSQL may still quote a rejected value
    # in its own message, so exception text must never reach logs or clients.
    assert "SQL parameters hidden" in str(raised.value)

    application = create_app(settings(tmp_path), database=database)

    @application.post("/api/probe")
    def write(session: SessionDep) -> dict:
        session.execute(
            text("INSERT INTO probe VALUES (1, :amount)"),
            {"amount": f"not-a-number {SENTINEL}"},
        )
        return {}

    caplog.set_level(logging.DEBUG)
    with TestClient(application, raise_server_exceptions=False) as client:
        session_for(client)
        response = client.post("/api/probe")
    assert response.status_code == 500
    assert response.json()["error"]["code"] == "INTERNAL_ERROR"
    assert SENTINEL not in response.text
    assert SENTINEL not in caplog.text


# --- migrations -----------------------------------------------------------


def test_migrations_reach_head_and_match_the_models(database):
    with database.engine.connect() as connection:
        version = connection.execute(
            text("SELECT version_num FROM alembic_version")
        ).scalar_one()
        assert version == "0011_oe_workspace_draft"
        context = MigrationContext.configure(connection)
        assert compare_metadata(context, Base.metadata) == []


def test_sessions_use_utc(database):
    with database.transaction() as session:
        assert session.execute(text("SHOW TIME ZONE")).scalar_one() == "UTC"
