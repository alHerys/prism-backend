"""Akun, sign in, session and sign out through the HTTP API (data-contracts §20).

Synthetic accounts only. Passwords here are throwaway test values.
"""

import hashlib
from datetime import UTC, datetime, timedelta

import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from app.core.config import Settings
from app.core.database import Database
from app.main import create_app
from app.modules.accounts import cli
from app.modules.accounts.api.guard import CurrentAccount
from app.modules.accounts.application.service import AccountService
from app.modules.accounts.infrastructure.passwords import Passwords
from app.modules.accounts.infrastructure.tables import (
    AccountRow,
    AccountSessionRow,
    SignInAttemptRow,
)

MEMBER_PASSWORD = "uji-sintetis-anggota-1"
ADMIN_PASSWORD = "uji-sintetis-admin-12"
# The session cookie is Secure, so the test client talks HTTPS.
HTTPS = "https://testserver"
INVALID = {"status": "FAILED", "error_code": "INVALID_CREDENTIALS"}


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 11, 24, 1, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def accounts(clock: Clock) -> AccountService:
    # Cheap Argon2 parameters keep the suite fast; production uses the defaults.
    fast = PasswordHasher(time_cost=1, memory_cost=1024, parallelism=1)
    return AccountService(Passwords(fast), clock=clock)


def run_cli(database, accounts, *argv: str, passwords=()) -> int:
    typed = iter(passwords)
    return cli.main(
        list(argv),
        read_password=lambda _prompt: next(typed),
        database=database,
        accounts=accounts,
    )


@pytest.fixture
def seeded(database: Database, accounts: AccountService):
    assert (
        run_cli(
            database,
            accounts,
            "create-member",
            "--name",
            "Dewi Anggraini",
            "--email",
            "  Dewi@Contoh.Test ",
            passwords=(MEMBER_PASSWORD, MEMBER_PASSWORD),
        )
        == 0
    )
    assert (
        run_cli(
            database,
            accounts,
            "create-admin",
            "--name",
            "Admin Uji",
            "--username",
            "admin-uji",
            passwords=(ADMIN_PASSWORD, ADMIN_PASSWORD),
        )
        == 0
    )


def build_app(database, accounts, tmp_path, **settings):
    application = create_app(
        Settings(_env_file=None, upload_root=tmp_path / "runtime", **settings),
        database=database,
        account_service=accounts,
    )

    @application.get("/api/probe")
    def probe(account: CurrentAccount) -> dict:
        return {"name": account.name}

    @application.post("/api/probe")
    def probe_command(account: CurrentAccount) -> dict:
        return {"name": account.name}

    return application


@pytest.fixture
def client(database, accounts, seeded, tmp_path):
    with TestClient(
        build_app(database, accounts, tmp_path), base_url=HTTPS
    ) as test_client:
        yield test_client


def sign_in(client, identifier="dewi@contoh.test", password=MEMBER_PASSWORD, **kw):
    return client.post(
        "/api/sign-in", json={"identifier": identifier, "password": password}, **kw
    )


def set_cookie_header(response) -> str:
    return response.headers["set-cookie"]


# --- sign in ----------------------------------------------------------------


def test_member_signs_in_with_email_in_any_case_and_with_spaces(client):
    response = sign_in(client, identifier="  DEWI@contoh.TEST  ")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "SIGNED_IN"
    assert set(body) == {"status", "account"}
    account = body["account"]
    assert set(account) == {"id", "name", "email", "username", "role"}
    assert account["name"] == "Dewi Anggraini"
    assert account["email"] == "dewi@contoh.test"
    assert account["username"] is None
    assert account["role"] == "MEMBER"
    assert "hash" not in response.text and "argon2" not in response.text


def test_admin_signs_in_with_username(client):
    body = sign_in(client, identifier="Admin-Uji", password=ADMIN_PASSWORD).json()
    assert body["status"] == "SIGNED_IN"
    assert body["account"]["username"] == "admin-uji"
    assert body["account"]["email"] is None
    assert body["account"]["role"] == "ADMIN"


def test_admin_username_may_contain_single_spaces(client, database, accounts):
    created = run_cli(
        database,
        accounts,
        "create-admin",
        "--name",
        "Admin Dua Kata",
        "--username",
        "Admin Dua Kata",
        passwords=(ADMIN_PASSWORD, ADMIN_PASSWORD),
    )
    assert created == 0
    body = sign_in(
        client, identifier=" admin DUA kata ", password=ADMIN_PASSWORD
    ).json()
    assert body["status"] == "SIGNED_IN"
    assert body["account"]["username"] == "admin dua kata"


@pytest.mark.parametrize("username", ["ab", "dua  spasi", "admin@uji", "a" * 65])
def test_admin_username_outside_the_rule_is_refused(database, accounts, username):
    refused = run_cli(
        database,
        accounts,
        "create-admin",
        "--name",
        "Admin Uji",
        "--username",
        username,
        passwords=(ADMIN_PASSWORD, ADMIN_PASSWORD),
    )
    assert refused != 0


def test_unknown_identifier_and_wrong_password_answer_the_same(client):
    unknown = sign_in(client, identifier="tidak-ada@contoh.test")
    wrong = sign_in(client, password="password-yang-salah")
    assert unknown.status_code == wrong.status_code == 200
    assert unknown.json() == wrong.json() == INVALID
    assert "set-cookie" not in unknown.headers and "set-cookie" not in wrong.headers


def test_password_is_stored_as_argon2_hash(database, seeded):
    with database.transaction() as db:
        stored = db.execute(
            select(AccountRow.password_hash).where(
                AccountRow.email == "dewi@contoh.test"
            )
        ).scalar_one()
    assert stored.startswith("$argon2id$")
    assert MEMBER_PASSWORD not in stored


def test_inactive_account_is_told_only_with_the_right_password(client, database):
    with database.transaction() as db:
        db.execute(update(AccountRow).values(active=False))
    assert sign_in(client, password="password-yang-salah").json() == INVALID
    assert sign_in(client).json() == {
        "status": "FAILED",
        "error_code": "ACCOUNT_INACTIVE",
    }


def test_five_failures_lock_the_identifier_for_fifteen_minutes(client, clock):
    for _ in range(4):
        assert sign_in(client, password="password-yang-salah").json() == INVALID
    assert sign_in(client, password="password-yang-salah").json() == {
        "status": "FAILED",
        "error_code": "TOO_MANY_ATTEMPTS",
        "retry_after_seconds": 900,
    }
    clock.advance(minutes=10)
    # Even the right password waits until the lock is over.
    locked = sign_in(client)
    assert locked.json() == {
        "status": "FAILED",
        "error_code": "TOO_MANY_ATTEMPTS",
        "retry_after_seconds": 300,
    }
    assert "set-cookie" not in locked.headers
    clock.advance(minutes=5)
    assert sign_in(client).json()["status"] == "SIGNED_IN"


def test_unknown_identifiers_lock_too(client):
    for _ in range(4):
        sign_in(client, identifier="orang@lain.test")
    assert sign_in(client, identifier="orang@lain.test").json()["error_code"] == (
        "TOO_MANY_ATTEMPTS"
    )
    # Another identifier is not affected.
    assert sign_in(client).json()["status"] == "SIGNED_IN"


def test_success_and_old_failures_reset_the_count(client, clock, database):
    for _ in range(4):
        sign_in(client, password="password-yang-salah")
    assert sign_in(client).json()["status"] == "SIGNED_IN"
    for _ in range(4):
        assert sign_in(client, password="password-yang-salah").json() == INVALID
    clock.advance(minutes=16)
    for _ in range(4):
        assert sign_in(client, password="password-yang-salah").json() == INVALID
    with database.transaction() as db:
        attempts = db.execute(select(SignInAttemptRow)).scalars().all()
    # Only a hash of the typed identifier is kept.
    assert [row.identifier_hash for row in attempts] == [
        hashlib.sha256(b"dewi@contoh.test").hexdigest()
    ]


def test_sign_in_request_is_bounded(client):
    response = client.post(
        "/api/sign-in", json={"identifier": "x" * 321, "password": "y"}
    )
    assert response.status_code == 422


# --- cookie and session -------------------------------------------------------


def test_session_cookie_attributes_and_only_its_hash_is_stored(client, database):
    response = sign_in(client)
    header = set_cookie_header(response)
    assert header.startswith("prism_session=")
    attributes = {part.strip().lower() for part in header.split(";")}
    assert "httponly" in attributes
    assert "path=/api" in attributes
    assert "samesite=lax" in attributes
    assert "secure" in attributes
    assert "max-age=28800" in attributes
    token = response.cookies["prism_session"]
    assert len(token) >= 40
    with database.transaction() as db:
        stored = db.execute(select(AccountSessionRow.token_hash)).scalars().all()
    assert stored == [hashlib.sha256(token.encode()).hexdigest()]


def test_local_development_may_turn_secure_off(database, accounts, seeded, tmp_path):
    application = build_app(database, accounts, tmp_path, session_cookie_secure=False)
    with TestClient(application) as plain:
        header = set_cookie_header(sign_in(plain))
    assert "secure" not in {part.strip().lower() for part in header.split(";")}


def test_session_survives_a_reload_and_expires_after_eight_hours(client, clock):
    assert client.get("/api/session").json() == {"status": "SIGNED_OUT"}
    sign_in(client)
    current = client.get("/api/session").json()
    assert current["status"] == "SIGNED_IN"
    assert current["account"]["email"] == "dewi@contoh.test"
    assert client.get("/api/probe").json() == {"name": "Dewi Anggraini"}

    clock.advance(hours=7, minutes=59)
    assert client.get("/api/probe").status_code == 200
    clock.advance(minutes=1)
    expired = client.get("/api/probe")
    assert expired.status_code == 401
    assert expired.json() == {"error_code": "SESSION_EXPIRED"}
    assert "prism_session=" in set_cookie_header(expired)
    assert client.get("/api/session").json() == {"status": "SIGNED_OUT"}


def test_signing_in_again_after_expiry_opens_a_new_session(client, clock):
    sign_in(client)
    clock.advance(hours=9)
    assert client.get("/api/probe").status_code == 401
    assert sign_in(client).json()["status"] == "SIGNED_IN"
    assert client.get("/api/probe").status_code == 200


def test_requests_without_a_session_are_refused(client):
    response = client.get("/api/probe")
    assert response.status_code == 401
    assert response.json() == {"error_code": "SESSION_EXPIRED"}
    client.cookies.set("prism_session", "token-yang-tidak-dikenal")
    assert client.get("/api/probe").json() == {"error_code": "SESSION_EXPIRED"}


def test_every_route_but_sign_in_session_sign_out_and_health_needs_a_session(
    client,
):
    open_routes = {
        ("POST", "/api/sign-in"),
        ("GET", "/api/session"),
        ("POST", "/api/sign-out"),
        ("GET", "/api/health"),
    }
    checked = 0
    paths = client.app.openapi()["paths"]  # pyright: ignore[reportAttributeAccessIssue]
    for template, operations in paths.items():
        path = template.replace("{", "").replace("}", "")
        for method in operations:
            if (method.upper(), template) in open_routes:
                continue
            response = client.request(method.upper(), path)
            assert response.status_code == 401, (method, template)
            assert response.json() == {"error_code": "SESSION_EXPIRED"}
            checked += 1
    assert checked > 20


def test_deactivating_ends_the_session_and_blocks_sign_in(client, database, accounts):
    sign_in(client)
    assert run_cli(database, accounts, "deactivate", "DEWI@contoh.test") == 0
    refused = client.get("/api/probe")
    assert refused.status_code == 403
    assert refused.json() == {"error_code": "ACCOUNT_INACTIVE"}
    with database.transaction() as db:
        assert db.execute(select(AccountSessionRow.ended_at)).scalar_one() is not None
    assert client.get("/api/session").json() == {"status": "SIGNED_OUT"}
    assert sign_in(client).json()["error_code"] == "ACCOUNT_INACTIVE"

    assert run_cli(database, accounts, "activate", "dewi@contoh.test") == 0
    # The ended session does not come back; signing in again does.
    assert client.get("/api/probe").json() == {"error_code": "SESSION_EXPIRED"}
    assert sign_in(client).json()["status"] == "SIGNED_IN"
    assert client.get("/api/probe").status_code == 200


def test_an_account_made_inactive_in_the_database_ends_its_session(client, database):
    sign_in(client)
    with database.transaction() as db:
        db.execute(update(AccountRow).values(active=False))
    assert client.get("/api/probe").json() == {"error_code": "ACCOUNT_INACTIVE"}
    with database.transaction() as db:
        assert db.execute(select(AccountSessionRow.ended_at)).scalar_one() is not None


def test_sign_out_ends_the_session_and_clears_the_cookie(client):
    sign_in(client)
    token = client.cookies["prism_session"]
    response = client.post("/api/sign-out")
    assert response.status_code == 200
    assert response.json() == {"status": "SIGNED_OUT"}
    header = set_cookie_header(response).lower()
    assert "max-age=0" in header and "path=/api" in header
    client.cookies.set("prism_session", token)
    assert client.get("/api/probe").json() == {"error_code": "SESSION_EXPIRED"}
    assert client.get("/api/session").json() == {"status": "SIGNED_OUT"}


def test_sign_out_without_a_session_still_answers_signed_out(client):
    assert client.post("/api/sign-out").json() == {"status": "SIGNED_OUT"}


# --- cross-site requests ------------------------------------------------------


@pytest.mark.parametrize(
    "headers",
    [
        {"Sec-Fetch-Site": "cross-site"},
        {"Sec-Fetch-Site": "same-site"},
        {"Origin": "https://penyerang.test"},
        {"Origin": "null"},
    ],
)
def test_cross_site_commands_are_refused(client, headers):
    refused = sign_in(client, headers=headers)
    assert refused.status_code == 403
    assert refused.json()["error"]["code"] == "CROSS_SITE_REQUEST"
    assert "set-cookie" not in refused.headers
    sign_in(client)
    command = client.post("/api/probe", headers=headers)
    assert command.status_code == 403
    sign_out = client.post("/api/sign-out", headers=headers)
    assert sign_out.status_code == 403
    assert client.get("/api/probe").status_code == 200


@pytest.mark.parametrize(
    "headers",
    [
        {"Sec-Fetch-Site": "same-origin", "Origin": "https://prism.contoh.test"},
        {"Origin": "http://localhost:5173"},
        {},
    ],
)
def test_same_origin_commands_pass(client, headers):
    assert sign_in(client, headers=headers).json()["status"] == "SIGNED_IN"
    assert client.post("/api/probe", headers=headers).status_code == 200


# --- API docs -----------------------------------------------------------------


def test_api_docs_are_off_unless_enabled(database, accounts, seeded, tmp_path):
    with TestClient(build_app(database, accounts, tmp_path), base_url=HTTPS) as default:
        assert default.get("/api/openapi.json").status_code == 401
        assert default.get("/api/docs").status_code == 401
        sign_in(default)
        assert default.get("/api/openapi.json").status_code == 404
        assert default.get("/api/docs").status_code == 404
    enabled = build_app(database, accounts, tmp_path, api_docs_enabled=True)
    with TestClient(enabled) as development:
        assert development.get("/api/openapi.json").status_code == 200
        assert development.get("/api/docs").status_code == 200


# --- server commands ----------------------------------------------------------


def test_cli_refuses_mismatched_short_and_duplicate_passwords(database, accounts):
    def create(email, first, second):
        return run_cli(
            database,
            accounts,
            "create-member",
            "--name",
            "Anggota Uji",
            "--email",
            email,
            passwords=(first, second),
        )

    assert create("a@contoh.test", MEMBER_PASSWORD, MEMBER_PASSWORD + "x") == 1
    assert create("a@contoh.test", "pendek", "pendek") == 1
    assert create("bukan-email", MEMBER_PASSWORD, MEMBER_PASSWORD) == 1
    assert create("a@contoh.test", MEMBER_PASSWORD, MEMBER_PASSWORD) == 0
    assert create("A@Contoh.Test", MEMBER_PASSWORD, MEMBER_PASSWORD) == 1
    with database.transaction() as db:
        assert len(db.execute(select(AccountRow)).all()) == 1


def test_cli_takes_no_password_argument(database, accounts):
    with pytest.raises(SystemExit):
        run_cli(
            database,
            accounts,
            "create-member",
            "--name",
            "Anggota",
            "--email",
            "a@contoh.test",
            "--password",
            MEMBER_PASSWORD,
        )


def test_cli_needs_a_terminal_to_read_the_password(monkeypatch):
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    with pytest.raises(cli.PromptUnavailable):
        cli.read_typed_password("Password baru: ")


def test_set_password_replaces_it_and_ends_sessions(client, database, accounts):
    sign_in(client)
    new_password = "password-baru-sintetis"
    assert (
        run_cli(
            database,
            accounts,
            "set-password",
            "dewi@contoh.test",
            passwords=(new_password, new_password),
        )
        == 0
    )
    assert client.get("/api/probe").json() == {"error_code": "SESSION_EXPIRED"}
    assert sign_in(client).json() == INVALID
    assert sign_in(client, password=new_password).json()["status"] == "SIGNED_IN"


def test_unknown_account_commands_fail(database, accounts):
    assert run_cli(database, accounts, "deactivate", "siapa@contoh.test") == 1
    assert run_cli(database, accounts, "set-password", "siapa", passwords=()) == 1
