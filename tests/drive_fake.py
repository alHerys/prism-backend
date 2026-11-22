"""An in-memory Google Drive for tests: folders, files, shortcuts and the
failures the real client reports. It lives in `tests/`, which the image never
contains, so no build of PRISM can read a pretend Drive."""

import asyncio
from dataclasses import replace

from app.modules.drive.contracts import (
    FOLDER_MIME,
    SHEET_MIME,
    SHORTCUT_MIME,
    DriveFailure,
    DriveItem,
    Shortcut,
)


class FakeDrive:
    def __init__(self, *, page_size: int = 2):
        self.items: dict[str, DriveItem] = {}
        self.content: dict[str, bytes] = {}
        self.children_of: dict[str, list[str]] = {}
        # (operation, id) → failure; operations: get, list, download.
        self.failures: dict[tuple[str, str], DriveFailure] = {}
        # Files whose version moves on while they are downloaded.
        self.changing: set[str] = set()
        self.page_size = page_size
        self.calls: list[tuple[str, str]] = []
        # When set, every download waits for it.
        self.gate: asyncio.Event | None = None

    # --- building -------------------------------------------------------------

    def folder(
        self,
        folder_id: str,
        name: str = "Folder Pengadaan",
        *,
        parent: str | None = None,
        trashed: bool = False,
        listable: bool = True,
        resource_key: str | None = None,
    ) -> str:
        self.items[folder_id] = DriveItem(
            id=folder_id,
            name=name,
            mime_type=FOLDER_MIME,
            trashed=trashed,
            can_list_children=listable,
            resource_key=resource_key,
        )
        self.children_of.setdefault(folder_id, [])
        if parent is not None:
            self.children_of[parent].append(folder_id)
        return folder_id

    def file(
        self,
        parent: str | None,
        file_id: str,
        name: str,
        mime_type: str,
        content: bytes | None = None,
        *,
        size: int | None = None,
        version: str = "1",
        can_download: bool = True,
        shortcut: str | None = None,
        trashed: bool = False,
    ) -> str:
        if (
            size is None
            and content is not None
            and mime_type
            not in (
                SHEET_MIME,
                SHORTCUT_MIME,
            )
        ):
            size = len(content)
        self.items[file_id] = DriveItem(
            id=file_id,
            name=name,
            mime_type=SHORTCUT_MIME if shortcut else mime_type,
            size=size,
            version=version,
            can_download=can_download,
            trashed=trashed,
            shortcut=Shortcut(shortcut, mime_type) if shortcut else None,
        )
        if content is not None:
            self.content[file_id] = content
        if parent is not None:
            self.children_of[parent].append(file_id)
        return file_id

    def change(self, file_id: str, content: bytes) -> None:
        """Someone saves a new version on Drive."""
        item = self.items[file_id]
        self.items[file_id] = replace(
            item,
            version=str(int(item.version) + 1),
            size=len(content) if item.size is not None else None,
        )
        self.content[file_id] = content

    def fail(self, operation: str, item_id: str, kind: str, detail: str = "") -> None:
        self.failures[(operation, item_id)] = DriveFailure(kind, detail)  # pyright: ignore[reportArgumentType]

    # --- DriveClient ------------------------------------------------------------

    def _raise(self, operation: str, item_id: str) -> None:
        failure = self.failures.get((operation, item_id))
        if failure is not None:
            raise failure

    async def get(self, file_id: str, resource_key: str | None = None) -> DriveItem:
        self.calls.append(("get", file_id))
        self._raise("get", file_id)
        item = self.items.get(file_id)
        if item is None or (item.resource_key and item.resource_key != resource_key):
            raise DriveFailure("NOT_FOUND")
        return item

    async def children(
        self, folder: DriveItem, page_token: str | None = None
    ) -> tuple[list[DriveItem], str | None]:
        self.calls.append(("list", folder.id))
        self._raise("list", folder.id)
        ids = [
            i for i in self.children_of.get(folder.id, []) if not self.items[i].trashed
        ]
        start = int(page_token or 0)
        page = ids[start : start + self.page_size]
        following = start + self.page_size
        return (
            [self.items[i] for i in page],
            str(following) if following < len(ids) else None,
        )

    async def download(self, item: DriveItem, limit: int) -> bytes:
        self.calls.append(("download", item.id))
        if self.gate is not None:
            await self.gate.wait()
        self._raise("download", item.id)
        content = self.content[item.id]
        if item.id in self.changing:
            stored = self.items[item.id]
            self.items[item.id] = replace(stored, version=str(int(stored.version) + 1))
        if len(content) > limit:
            raise DriveFailure("TOO_LARGE")
        return content
