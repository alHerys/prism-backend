"""Google Drive API v3 with a service account, read-only.

`google-auth` only signs the service account's token request (scope
`drive.readonly`); every Drive call goes through httpx. Nothing here writes to
Drive. The key, the token and file content never reach a log or an error
message: failures carry Drive's reason code only.
"""

import asyncio
import json
import logging
import random
import re
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import httpx

from app.core.config import Settings

from ..contracts import (
    SHEET_MIME,
    XLSX_MIME,
    DriveFailure,
    DriveItem,
    FailureKind,
    Shortcut,
)

logger = logging.getLogger("app.drive")

API = "https://www.googleapis.com/drive/v3"
SCOPE = "https://www.googleapis.com/auth/drive.readonly"
FIELDS = (
    "id,name,mimeType,size,version,trashed,resourceKey,driveId,"
    "capabilities(canDownload,canListChildren),"
    "shortcutDetails(targetId,targetMimeType,targetResourceKey)"
)
DRIVE_ID = re.compile(r"[A-Za-z0-9_-]{1,200}")
BUSY_REASONS = {"rateLimitExceeded", "userRateLimitExceeded", "backendError"}
NOT_DOWNLOADABLE_REASONS = {
    "fileNotDownloadable",
    "cannotDownloadAbusiveFile",
    "downloadQuotaExceeded",
    "cannotExportFile",
    "fileNotExportable",
    "downloadRestrictedForRevision",
}
ADMIN_REASONS = {"domainPolicy", "appNotAuthorizedToFile"}
# The answer of an error is read only this far.
ERROR_BYTES = 64 * 1024


class ServiceAccountToken:
    """An access token for the service account, refreshed before it expires.
    The refresh is google-auth's, run off the event loop."""

    def __init__(self, info: dict[str, Any]):
        from google.oauth2 import service_account

        self._credentials = service_account.Credentials.from_service_account_info(
            info, scopes=[SCOPE]
        )
        self._lock = asyncio.Lock()

    @property
    def account_email(self) -> str:
        return self._credentials.service_account_email

    def _refresh(self) -> None:
        import urllib3
        from google.auth.transport.urllib3 import Request

        self._credentials.refresh(Request(urllib3.PoolManager(timeout=20.0)))

    async def token(self, *, renew: bool = False) -> str:
        from google.auth import exceptions

        async with self._lock:
            if renew or not self._credentials.valid:
                try:
                    await asyncio.to_thread(self._refresh)
                except exceptions.TransportError as exc:
                    raise DriveFailure("NETWORK", "token") from exc
                except exceptions.GoogleAuthError as exc:
                    raise DriveFailure("AUTH", "token") from exc
            return self._credentials.token  # pyright: ignore[reportReturnType]


TokenSource = Callable[..., Awaitable[str]]


def read_service_account(settings: Settings) -> dict[str, Any] | None:
    """The key from the environment (hosting) or a file outside the repo
    (local). None, with a log line that names no value, when absent or not a
    service account key."""
    raw = settings.drive_service_account_json.get_secret_value().strip()
    where = "PRISM_DRIVE_SERVICE_ACCOUNT_JSON"
    if not raw and settings.drive_service_account_file is not None:
        where = "PRISM_DRIVE_SERVICE_ACCOUNT_FILE"
        try:
            raw = Path(settings.drive_service_account_file).read_text("utf-8")
        except OSError:
            logger.warning("Drive key file in %s could not be read", where)
            return None
    if not raw:
        return None
    try:
        info = json.loads(raw)
    except ValueError:
        logger.warning("Drive key in %s is not JSON", where)
        return None
    if (
        not isinstance(info, dict)
        or info.get("type") != "service_account"
        or not info.get("client_email")
        or not info.get("private_key")
    ):
        logger.warning("Drive key in %s is not a service account key", where)
        return None
    return info


def _item(data: dict[str, Any]) -> DriveItem:
    capabilities = data.get("capabilities") or {}
    shortcut = data.get("shortcutDetails")
    size = data.get("size")
    return DriveItem(
        id=str(data["id"]),
        name=str(data.get("name") or "").strip()[:1000] or "(tanpa nama)",
        mime_type=str(data.get("mimeType") or ""),
        size=int(size) if size is not None else None,
        version=str(data.get("version") or "1")[:40],
        trashed=bool(data.get("trashed", False)),
        can_download=bool(capabilities.get("canDownload", True)),
        can_list_children=bool(capabilities.get("canListChildren", False)),
        resource_key=data.get("resourceKey"),
        drive_id=data.get("driveId"),
        shortcut=Shortcut(
            str(shortcut.get("targetId") or ""),
            str(shortcut.get("targetMimeType") or ""),
            shortcut.get("targetResourceKey"),
        )
        if isinstance(shortcut, dict)
        else None,
    )


def _reason(status: int, body: bytes) -> str:
    try:
        error = json.loads(body)["error"]
        errors = error.get("errors") or []
        if errors and isinstance(errors[0], dict) and errors[0].get("reason"):
            return str(errors[0]["reason"])[:60]
        return str(error.get("status") or "")[:60]
    except ValueError, KeyError, TypeError, AttributeError:
        return ""


def _failure(status: int, reason: str) -> DriveFailure:
    kind: FailureKind
    if status == 401:
        kind = "AUTH"
    elif status == 404:
        kind = "NOT_FOUND"
    elif status == 429 or status >= 500 or reason in BUSY_REASONS:
        kind = "BUSY"
    elif reason == "exportSizeLimitExceeded":
        kind = "TOO_LARGE"
    elif reason in NOT_DOWNLOADABLE_REASONS:
        kind = "NOT_DOWNLOADABLE"
    elif reason in ADMIN_REASONS:
        kind = "ADMIN_RESTRICTED"
    elif reason == "dailyLimitExceeded":
        kind = "BUSY"
    else:
        kind = "FORBIDDEN"
    return DriveFailure(kind, f"{status} {reason}".strip())


class GoogleDriveClient:
    def __init__(
        self,
        token: TokenSource,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        attempts: int = 3,
        timeout: float = 60.0,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ):
        self._token = token
        self._transport = transport
        self._attempts = attempts
        self._timeout = timeout
        self._sleep = sleep

    def _client(self) -> httpx.AsyncClient:
        # One client per call: the check runs on whichever loop started it.
        return httpx.AsyncClient(
            transport=self._transport,
            timeout=httpx.Timeout(self._timeout, connect=15.0),
            follow_redirects=False,
        )

    async def _headers(self, keys: dict[str, str], renew: bool) -> dict[str, str]:
        headers = {"Authorization": f"Bearer {await self._token(renew=renew)}"}
        if keys:
            # Link-shared items need their resource key (Drive "resource keys").
            headers["X-Goog-Drive-Resource-Keys"] = ",".join(
                f"{item}/{key}" for item, key in keys.items()
            )
        return headers

    async def _call(
        self,
        url: str,
        params: dict[str, Any],
        keys: dict[str, str],
        read: Callable[[httpx.Response], Awaitable[Any]],
    ) -> Any:
        renewed = False
        attempt = 0
        while True:
            attempt += 1
            try:
                async with self._client() as client:
                    headers = await self._headers(keys, renewed)
                    async with client.stream(
                        "GET", url, params=params, headers=headers
                    ) as response:
                        if response.status_code == 200:
                            return await read(response)
                        body = b""
                        async for chunk in response.aiter_bytes():
                            body += chunk
                            if len(body) > ERROR_BYTES:
                                break
                        failure = _failure(
                            response.status_code, _reason(response.status_code, body)
                        )
            except httpx.HTTPError as exc:
                failure = DriveFailure("NETWORK", type(exc).__name__)
            if failure.kind == "AUTH" and not renewed:
                # An expired token is renewed once.
                renewed = True
                attempt -= 1
                continue
            if failure.kind in ("BUSY", "NETWORK") and attempt < self._attempts:
                if "dailyLimitExceeded" not in failure.detail:
                    await self._sleep(2 ** (attempt - 1) + random.random())
                    continue
            raise failure

    async def get(self, file_id: str, resource_key: str | None = None) -> DriveItem:
        if not DRIVE_ID.fullmatch(file_id):
            raise DriveFailure("NOT_FOUND")

        async def read(response: httpx.Response) -> DriveItem:
            return _item(json.loads(await response.aread()))

        return await self._call(
            f"{API}/files/{file_id}",
            {"fields": FIELDS, "supportsAllDrives": "true"},
            {file_id: resource_key} if resource_key else {},
            read,
        )

    async def children(
        self, folder: DriveItem, page_token: str | None = None
    ) -> tuple[list[DriveItem], str | None]:
        if not DRIVE_ID.fullmatch(folder.id):
            raise DriveFailure("NOT_FOUND")
        params: dict[str, Any] = {
            "q": f"'{folder.id}' in parents and trashed = false",
            "fields": f"nextPageToken,files({FIELDS})",
            "pageSize": "1000",
            "orderBy": "name_natural",
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
        }
        if folder.drive_id and DRIVE_ID.fullmatch(folder.drive_id):
            params |= {"corpora": "drive", "driveId": folder.drive_id}
        if page_token:
            params["pageToken"] = page_token[:2000]

        async def read(response: httpx.Response) -> tuple[list[DriveItem], str | None]:
            data = json.loads(await response.aread())
            items = [_item(entry) for entry in data.get("files") or []]
            return items, data.get("nextPageToken") or None

        return await self._call(
            f"{API}/files",
            params,
            {folder.id: folder.resource_key} if folder.resource_key else {},
            read,
        )

    async def download(self, item: DriveItem, limit: int) -> bytes:
        if not DRIVE_ID.fullmatch(item.id):
            raise DriveFailure("NOT_FOUND")
        if item.mime_type == SHEET_MIME:
            url = f"{API}/files/{item.id}/export"
            params = {"mimeType": XLSX_MIME}
        else:
            url = f"{API}/files/{item.id}"
            params = {"alt": "media", "supportsAllDrives": "true"}

        async def read(response: httpx.Response) -> bytes:
            content = bytearray()
            async for chunk in response.aiter_bytes():
                content.extend(chunk)
                if len(content) > limit:
                    raise DriveFailure("TOO_LARGE")
            return bytes(content)

        return await self._call(
            url,
            params,
            {item.id: item.resource_key} if item.resource_key else {},
            read,
        )


def build_drive_client(settings: Settings) -> GoogleDriveClient | None:
    info = read_service_account(settings)
    if info is None:
        return None
    try:
        token = ServiceAccountToken(info)
    except Exception:
        logger.warning("Drive service account key could not be loaded")
        return None
    return GoogleDriveClient(token.token)
