from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.core.config import Settings
from app.core.database import Database
from app.main import create_app


@pytest.fixture
def client(database: Database) -> TestClient:
    settings = Settings(
        _env_file=None,
        app_name="Test API",
        cors_origins=["http://localhost:5173"],
    )
    return TestClient(create_app(settings, database=database))


def test_health_checks_the_database(client: TestClient) -> None:
    response = client.get("/api/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "database": "ok"}


def test_environment_configures_application(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PRISM_APP_NAME", "Configured API")
    monkeypatch.setenv("PRISM_API_DOCS_ENABLED", "true")
    monkeypatch.setenv("PRISM_CORS_ORIGINS", '["http://localhost:6000"]')
    application = create_app(Settings(_env_file=None))
    with TestClient(application) as configured_client:
        assert configured_client.get("/api/openapi.json").json()["info"]["title"] == (
            "Configured API"
        )
        response = configured_client.get(
            "/api/health", headers={"Origin": "http://localhost:6000"}
        )
        assert response.headers["access-control-allow-origin"] == (
            "http://localhost:6000"
        )


def test_defaults_without_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PRISM_APP_NAME", raising=False)
    monkeypatch.delenv("PRISM_CORS_ORIGINS", raising=False)
    settings = Settings(_env_file=None)
    assert settings.app_name == "PRISM API"
    assert settings.cors_origins == ["http://localhost:5173"]


def test_dotenv_and_environment_precedence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("PRISM_APP_NAME", raising=False)
    monkeypatch.delenv("PRISM_CORS_ORIGINS", raising=False)
    (tmp_path / ".env").write_text(
        'PRISM_APP_NAME="File API"\nPRISM_CORS_ORIGINS=\'["http://localhost:6000"]\'\n'
    )
    assert Settings().app_name == "File API"
    monkeypatch.setenv("PRISM_APP_NAME", "Environment API")
    settings = Settings()
    assert settings.app_name == "Environment API"
    assert settings.cors_origins == ["http://localhost:6000"]


@pytest.mark.parametrize("origin", ["*", "http://*.example.com"])
def test_wildcard_origins_are_rejected(origin: str) -> None:
    with pytest.raises(ValidationError, match="wildcards are not allowed"):
        Settings(_env_file=None, cors_origins=[origin])


def test_allowed_origin_preflight(client: TestClient) -> None:
    response = client.options(
        "/api/health",
        headers={
            "Origin": "http://localhost:5173",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == ("http://localhost:5173")
    assert "access-control-allow-credentials" not in response.headers


def test_unconfigured_origin_preflight_is_rejected(client: TestClient) -> None:
    response = client.options(
        "/api/health",
        headers={
            "Origin": "http://unconfigured.example",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert response.status_code == 400
    assert "access-control-allow-origin" not in response.headers
