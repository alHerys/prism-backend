"""The Google Drive client against a pretend Drive API (httpx MockTransport):
which requests it makes and how Drive's answers become failures. No network,
no real key."""

import asyncio
import json
import logging

import httpx
import pytest

from app.core.config import Settings
from app.modules.drive.contracts import SHEET_MIME, XLSX_MIME, DriveFailure, DriveItem
from app.modules.drive.infrastructure.google_client import (
    GoogleDriveClient,
    build_drive_client,
    read_service_account,
)

FOLDER = DriveItem(
    id="folder-a", name="F", mime_type="application/vnd.google-apps.folder"
)


class Tokens:
    def __init__(self):
        self.renewed = 0

    async def __call__(self, *, renew: bool = False) -> str:
        if renew:
            self.renewed += 1
        return f"token-{self.renewed}"


def client_for(handler, tokens=None, attempts=3):
    sleeps: list[float] = []

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)

    client = GoogleDriveClient(
        tokens or Tokens(),
        transport=httpx.MockTransport(handler),
        attempts=attempts,
        sleep=sleep,
    )
    return client, sleeps


def error(status: int, reason: str = "") -> httpx.Response:
    body = {"error": {"code": status, "errors": [{"reason": reason}] if reason else []}}
    return httpx.Response(status, json=body)


def run(coroutine):
    return asyncio.run(coroutine)


def test_get_reads_the_metadata_with_the_resource_key_and_all_drives():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            json={
                "id": "folder-a",
                "name": "Folder",
                "mimeType": "application/vnd.google-apps.folder",
                "version": "7",
                "driveId": "0Adrive",
                "capabilities": {"canListChildren": True, "canDownload": True},
            },
        )

    client, _ = client_for(handler)
    item = run(client.get("folder-a", "kunci"))
    assert item.can_list_children and item.version == "7" and item.drive_id == "0Adrive"
    request = seen[0]
    assert request.method == "GET"
    assert request.url.path == "/drive/v3/files/folder-a"
    assert request.url.params["supportsAllDrives"] == "true"
    assert request.headers["authorization"] == "Bearer token-0"
    assert request.headers["x-goog-drive-resource-keys"] == "folder-a/kunci"


def test_children_page_through_the_folder_in_its_shared_drive():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            json={
                "files": [
                    {"id": "f1", "name": "OE.xlsx", "mimeType": XLSX_MIME, "size": "12"}
                ],
                "nextPageToken": "next",
            },
        )

    client, _ = client_for(handler)
    folder = DriveItem(
        id="folder-a",
        name="F",
        mime_type="application/vnd.google-apps.folder",
        drive_id="0Ad",
    )
    items, token = run(client.children(folder, "page-2"))
    assert [(i.id, i.size) for i in items] == [("f1", 12)] and token == "next"
    params = seen[0].url.params
    assert params["q"] == "'folder-a' in parents and trashed = false"
    assert params["includeItemsFromAllDrives"] == "true"
    assert (params["corpora"], params["driveId"]) == ("drive", "0Ad")
    assert params["pageToken"] == "page-2"


def test_a_google_sheet_is_exported_as_xlsx_and_a_file_is_downloaded():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, content=b"PK-bytes")

    client, _ = client_for(handler)
    sheet = DriveItem(id="s1", name="Penawaran", mime_type=SHEET_MIME)
    pdf = DriveItem(id="p1", name="A5.pdf", mime_type="application/pdf", size=8)
    assert run(client.download(sheet, 100)) == b"PK-bytes"
    assert run(client.download(pdf, 100)) == b"PK-bytes"
    assert seen[0].url.path == "/drive/v3/files/s1/export"
    assert seen[0].url.params["mimeType"] == XLSX_MIME
    assert seen[1].url.path == "/drive/v3/files/p1"
    assert seen[1].url.params["alt"] == "media"


def test_a_download_past_the_limit_stops_as_too_large():
    client, _ = client_for(lambda request: httpx.Response(200, content=b"x" * 50))
    item = DriveItem(id="p1", name="A5.pdf", mime_type="application/pdf")
    with pytest.raises(DriveFailure) as failure:
        run(client.download(item, 10))
    assert failure.value.kind == "TOO_LARGE"


@pytest.mark.parametrize(
    ("status", "reason", "kind"),
    [
        (404, "notFound", "NOT_FOUND"),
        (403, "insufficientFilePermissions", "FORBIDDEN"),
        (403, "domainPolicy", "ADMIN_RESTRICTED"),
        (403, "fileNotDownloadable", "NOT_DOWNLOADABLE"),
        (403, "cannotDownloadAbusiveFile", "NOT_DOWNLOADABLE"),
        (403, "exportSizeLimitExceeded", "TOO_LARGE"),
        (403, "dailyLimitExceeded", "BUSY"),
    ],
)
def test_drive_errors_become_failure_kinds_without_retrying(status, reason, kind):
    calls = []

    def handler(request):
        calls.append(request)
        return error(status, reason)

    client, sleeps = client_for(handler)
    with pytest.raises(DriveFailure) as failure:
        run(client.get("f1"))
    assert failure.value.kind == kind
    assert len(calls) == 1 and sleeps == []


@pytest.mark.parametrize(
    "answer",
    [
        error(429),
        error(403, "userRateLimitExceeded"),
        error(403, "rateLimitExceeded"),
        error(503),
    ],
)
def test_busy_answers_are_retried_with_backoff_then_reported(answer):
    calls = []

    def handler(request):
        calls.append(request)
        return answer

    client, sleeps = client_for(handler)
    with pytest.raises(DriveFailure) as failure:
        run(client.get("f1"))
    assert failure.value.kind == "BUSY"
    assert len(calls) == 3 and len(sleeps) == 2 and sleeps[1] > sleeps[0]


def test_a_busy_drive_that_recovers_answers():
    answers = [
        error(503),
        httpx.Response(200, json={"id": "f1", "name": "A", "mimeType": "x"}),
    ]
    client, _ = client_for(lambda request: answers.pop(0))
    assert run(client.get("f1")).id == "f1"


def test_a_lost_connection_is_retried_then_reported():
    def handler(request):
        raise httpx.ConnectError("no route")

    client, sleeps = client_for(handler)
    with pytest.raises(DriveFailure) as failure:
        run(client.get("f1"))
    assert failure.value.kind == "NETWORK" and len(sleeps) == 2


def test_an_expired_token_is_renewed_once():
    tokens = Tokens()
    seen = []

    def handler(request):
        seen.append(request.headers["authorization"])
        if len(seen) == 1:
            return error(401, "authError")
        return httpx.Response(200, json={"id": "f1", "name": "A", "mimeType": "x"})

    client, _ = client_for(handler, tokens)
    run(client.get("f1"))
    assert seen == ["Bearer token-0", "Bearer token-1"]
    refused, _ = client_for(lambda request: error(401, "authError"), Tokens())
    with pytest.raises(DriveFailure) as failure:
        run(refused.get("f1"))
    assert failure.value.kind == "AUTH"


def test_an_id_that_is_not_a_drive_id_is_never_sent():
    client, _ = client_for(lambda request: pytest.fail("no request expected"))
    with pytest.raises(DriveFailure):
        run(client.get("a'b or 1=1"))
    with pytest.raises(DriveFailure):
        run(client.children(DriveItem(id="x' in parents", name="F", mime_type="m")))


def settings(**values) -> Settings:
    return Settings(_env_file=None, **values)  # pyright: ignore[reportCallIssue]


def test_without_a_key_there_is_no_drive_client():
    assert build_drive_client(settings()) is None


def test_a_key_that_is_not_a_service_account_is_refused_without_showing_it(
    tmp_path, caplog
):
    caplog.set_level(logging.WARNING, logger="app.drive")
    secret = "rahasia-yang-tidak-boleh-tampil"
    assert read_service_account(settings(drive_service_account_json=secret)) is None
    key = {"type": "authorized_user", "client_secret": secret}
    assert (
        read_service_account(settings(drive_service_account_json=json.dumps(key)))
        is None
    )
    path = tmp_path / "kunci.json"
    path.write_text(json.dumps(key))
    assert read_service_account(settings(drive_service_account_file=path)) is None
    missing = tmp_path / "tidak-ada.json"
    assert read_service_account(settings(drive_service_account_file=missing)) is None
    assert secret not in caplog.text
    assert str(tmp_path) not in caplog.text


def test_a_service_account_key_from_the_environment_or_a_file_is_read(tmp_path):
    key = {
        "type": "service_account",
        "client_email": "prism@contoh.iam.gserviceaccount.com",
        "private_key": "-----BEGIN PRIVATE KEY-----\nfiktif\n-----END KEY-----\n",
    }
    assert (
        read_service_account(settings(drive_service_account_json=json.dumps(key)))
        == key
    )
    path = tmp_path / "kunci.json"
    path.write_text(json.dumps(key))
    assert read_service_account(settings(drive_service_account_file=path)) == key
    # The environment wins over the file.
    other = {**key, "client_email": "lain@contoh.iam.gserviceaccount.com"}
    both = settings(
        drive_service_account_json=json.dumps(other), drive_service_account_file=path
    )
    assert read_service_account(both) == other
    # Settings never print the key.
    assert "fiktif" not in repr(settings(drive_service_account_json=json.dumps(key)))


def test_a_valid_service_account_key_gives_a_client_without_calling_google():
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = private.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    key = {
        "type": "service_account",
        "client_email": "prism@contoh.iam.gserviceaccount.com",
        "private_key": pem,
        "token_uri": "https://oauth2.googleapis.com/token",
    }
    client = build_drive_client(settings(drive_service_account_json=json.dumps(key)))
    assert isinstance(client, GoogleDriveClient)
