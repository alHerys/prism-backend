"""Periksa folder: reads one Folder Pengadaan from Drive and answers a
FolderCheck (data-contracts §19.1).

The check runs as a task of this server process, started by the request that
asked for it; there is no queue. Its progress and its answer are written to
PostgreSQL, so any request can read them, Batal can stop it, and a check whose
process died reads as interrupted. Folder content is untrusted: names are only
shown, files are validated before anything reads them, and only the folder's
own files are read (no subfolders).
"""

import asyncio
import hashlib
import io
import logging
import uuid
import zipfile
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from typing import Any, TypeVar

from defusedxml import ElementTree
from starlette.concurrency import run_in_threadpool

from app.core.database import Database
from app.modules.documents.application.ports import OriginalFiles
from app.modules.documents.contracts import DocumentError
from app.modules.documents.infrastructure.validation import (
    SHEET_NS,
    StructuralContentValidator,
)
from app.modules.extraction.contracts import ExtractionFailed, VendorNameFinder
from app.modules.extraction.service import FormA5Extraction

from ..contracts import (
    FOLDER_MIME,
    SHORTCUT_MIME,
    CheckError,
    DriveClient,
    DriveFailure,
    DriveItem,
    FileProblem,
    FolderTarget,
    format_of,
)
from ..domain import workbook
from ..domain.guess import guess_role, match_known, vendor_in_cells
from . import service
from .service import Baseline, KeptFile

logger = logging.getLogger("app.drive")
T = TypeVar("T")

# A folder with more items than this is not a Folder Pengadaan.
MAX_ITEMS = 1000
# Files read at the same time: each Form A5 waits on the reader for seconds.
READ_AT_ONCE = 4
# A Rincian Penawaran goes to the Vendor reader a piece at a time, so that no
# more of it is sent than needed (Hery, 23 Nov 2026).
PIECE_LINES = 50
MAX_PIECES = 4
CONTENT_TYPES = {
    "pdf": "application/pdf",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}


class CheckFailed(Exception):
    def __init__(self, code: CheckError):
        self.code = code
        super().__init__(code)


class Cancelled(Exception):
    """Batal was pressed, or the check was found dead."""


@dataclass
class DriveChecks:
    """What a check needs; one per application."""

    database: Database
    files: OriginalFiles
    extraction: FormA5Extraction
    # None when the server has no service account key: no Drive call is made.
    client: DriveClient | None
    # Reads a Rincian Penawaran's Vendor when no cell names a known one; None
    # leaves that Vendor unknown.
    vendor_finder: VendorNameFinder | None = None
    max_bytes: int = 10 * 1024 * 1024
    check_seconds: float = 600
    tasks: dict[uuid.UUID, asyncio.Task] = field(default_factory=dict)

    async def transaction(self, work: Callable[..., T], *args: Any) -> T:
        def run() -> T:
            with self.database.transaction() as db:
                return work(db, *args)

        return await run_in_threadpool(run)

    def start(
        self,
        check_id: uuid.UUID,
        target: FolderTarget,
        baseline: Baseline | None,
        procurement_id: uuid.UUID,
    ) -> None:
        self.start_work(
            check_id, self._check(check_id, target, baseline, procurement_id)
        )

    def start_work(self, check_id: uuid.UUID, work: Coroutine[Any, Any, None]) -> None:
        """Runs `work`, the reading of one check, as a task of this process:
        Batal and shutdown reach it, and whatever stops it early is recorded."""
        task = asyncio.get_running_loop().create_task(self._guard(check_id, work))
        self.tasks[check_id] = task
        task.add_done_callback(lambda _: self.tasks.pop(check_id, None))

    def cancel(self, check_id: uuid.UUID) -> None:
        task = self.tasks.get(check_id)
        if task is not None:
            task.cancel()

    async def stop(self) -> None:
        """Server shutdown: running checks end as interrupted."""
        running = list(self.tasks.values())
        for task in running:
            task.cancel()
        if running:
            await asyncio.wait(running, timeout=5)

    async def _guard(
        self, check_id: uuid.UUID, work: Coroutine[Any, Any, None]
    ) -> None:
        try:
            async with asyncio.timeout(self.check_seconds):
                await work
        except Cancelled:
            # Batal already marked it; nothing was answered.
            return
        except asyncio.CancelledError:
            # Batal (already marked, so this changes nothing) or the server
            # stopping, which leaves the check interrupted.
            await self._fail(check_id, "CHECK_INTERRUPTED")
            return
        except CheckFailed as failed:
            await self._fail(check_id, failed.code)
        except TimeoutError:
            await self._fail(check_id, "CHECK_INTERRUPTED")
        except Exception as exc:
            # Only the type: messages and tracebacks may hold folder or file names.
            logger.error("Folder check stopped: %s", type(exc).__name__)
            await self._fail(check_id, "CHECK_INTERRUPTED")

    async def _fail(self, check_id: uuid.UUID, code: str) -> None:
        try:
            await self.transaction(service.fail_check, check_id, code)
        except Exception as exc:
            logger.error("Folder check failure not recorded: %s", type(exc).__name__)

    async def _progress(self, check_id: uuid.UUID, read: int, total: int) -> None:
        if not await self.transaction(service.record_progress, check_id, read, total):
            raise Cancelled()

    async def _check(
        self,
        check_id: uuid.UUID,
        target: FolderTarget,
        baseline: Baseline | None,
        procurement_id: uuid.UUID,
    ) -> None:
        client = self.client
        if client is None:
            raise CheckFailed("CHECK_INTERRUPTED")
        folder = await open_folder(client, target)
        items = await list_children(client, folder)
        if not items:
            raise CheckFailed("FOLDER_EMPTY")
        listed = items
        changes: dict[str, str] = {}
        if baseline is not None:
            for item in items:
                before = baseline.versions.get(item.id)
                if before is None:
                    changes[item.id] = "NEW"
                elif before != item.version or item.mime_type == SHORTCUT_MIME:
                    # A shortcut's own version stays when its target changes, so
                    # its target is read again and compared below.
                    changes[item.id] = "CHANGED"
            items = [item for item in items if item.id in changes]
        reads = await self.read_all(check_id, client, items)
        # The version a later "Periksa lagi" compares with: a shortcut's target's.
        versions = {item.id: item.version for item in listed}
        for read in reads:
            if read.source is not None:
                versions[read.item.id] = read.source.version
        if baseline is not None:
            reads = [
                read
                for read in reads
                if changes[read.item.id] == "NEW"
                or baseline.versions.get(read.item.id) != versions[read.item.id]
            ]
        listing = [{"id": item.id, "version": versions[item.id]} for item in listed]
        present = await self.transaction(service.presence, procurement_id)
        bid_vendors = await self._bid_vendors(reads, present)
        files, kept = _answer(reads, present, changes, bid_vendors)
        stored = await self.transaction(
            lambda db: service.finish_check(
                db,
                self.files,
                check_id,
                folder_id=folder.id,
                folder_name=folder.name,
                listing=listing,
                files=files,
                kept=kept,
            )
        )
        if not stored:
            raise Cancelled()

    async def _bid_vendors(
        self, reads: list[FileRead], present: service.Presence
    ) -> dict[str, str | None]:
        """The Vendor of each readable Rincian Penawaran, by file ID."""
        known = [
            vendor
            for read in reads
            if _role(read) == "FORM_A5" and (vendor := _form_a5_vendor(read, present))
        ]
        known += present.vendor_names
        by_content: dict[str | None, str | None] = {}
        vendors: dict[str, str | None] = {}
        for read in reads:
            if _role(read) != "VENDOR_BID" or read.rows is None:
                continue
            if read.sha256 not in by_content:
                by_content[read.sha256] = await self._bid_vendor(read.rows, known)
            vendors[read.item.id] = by_content[read.sha256]
        return vendors

    async def _bid_vendor(self, rows: list[list[str]], known: list[str]) -> str | None:
        vendor = vendor_in_cells((cell for row in rows for cell in row), known)
        if vendor is None and self.vendor_finder is not None:
            found = await self._find_vendor(rows)
            vendor = match_known(found, known) if found else None
        return _short(vendor)

    async def _find_vendor(self, rows: list[list[str]]) -> str | None:
        """Sends the workbook PIECE_LINES lines at a time, at most MAX_PIECES
        pieces, and stops at the first piece the name is found in."""
        assert self.vendor_finder is not None
        lines = [workbook.line(row) for row in rows[: PIECE_LINES * MAX_PIECES]]
        for start in range(0, len(lines), PIECE_LINES):
            try:
                found = await self.vendor_finder.find_vendor(
                    lines[start : start + PIECE_LINES]
                )
            except ExtractionFailed:
                return None
            if found and found.strip():
                return found.strip()
        return None

    async def read_all(
        self, check_id: uuid.UUID, client: DriveClient, items: list[DriveItem]
    ) -> list[FileRead]:
        """Reads up to READ_AT_ONCE files at the same time; the answer keeps
        the folder's order. One failure, or Batal, stops the other reads."""
        total = len(items)
        await self._progress(check_id, 0, total)
        limit = asyncio.Semaphore(READ_AT_ONCE)
        # Progress is written one at a time, so the count never goes back.
        recording = asyncio.Lock()
        done = 0

        async def read_one(item: DriveItem) -> FileRead:
            nonlocal done
            async with limit:
                read = await self.read_item(client, item)
            async with recording:
                done += 1
                await self._progress(check_id, done, total)
            return read

        try:
            async with asyncio.TaskGroup() as group:
                tasks = [group.create_task(read_one(item)) for item in items]
        except ExceptionGroup as failed:
            raise failed.exceptions[0] from None
        return [task.result() for task in tasks]

    async def read_item(self, client: DriveClient, item: DriveItem) -> FileRead:
        read = FileRead(item)
        source = item
        if item.mime_type == SHORTCUT_MIME:
            assert item.shortcut is not None
            try:
                source = await client.get(
                    item.shortcut.target_id, item.shortcut.target_resource_key
                )
            except DriveFailure as failure:
                if failure.kind in ("NOT_FOUND", "FORBIDDEN"):
                    return read.problem("BROKEN_SHORTCUT")
                raise _folder_failure(failure) from failure
            if source.trashed:
                return read.problem("BROKEN_SHORTCUT")
            read.source = source
        read.format = format_of(source.mime_type)
        if source.mime_type == FOLDER_MIME:
            read.format = "FOLDER"
            return read.problem("SUBFOLDER")
        if read.format == "OTHER":
            return read.problem("UNSUPPORTED_FORMAT")
        read.size = source.size
        if source.size is not None and source.size > self.max_bytes:
            return read.problem("TOO_LARGE")
        if not source.can_download:
            return read.problem("NOT_DOWNLOADABLE")
        try:
            content = await client.download(source, self.max_bytes)
            after = await client.get(source.id, source.resource_key)
        except DriveFailure as failure:
            if failure.kind == "TOO_LARGE":
                return read.problem("TOO_LARGE")
            if failure.kind in ("NOT_FOUND", "FORBIDDEN", "NOT_DOWNLOADABLE"):
                return read.problem("NOT_DOWNLOADABLE")
            if failure.kind == "ADMIN_RESTRICTED":
                return read.problem("NOT_DOWNLOADABLE")
            raise _folder_failure(failure) from failure
        if after.version != source.version:
            return read.problem("CHANGED_WHILE_READING")
        if not content or len(content) > self.max_bytes:
            return read.problem("TOO_LARGE" if content else "UNREADABLE")
        extension = "pdf" if read.format == "PDF" else "xlsx"
        try:
            await run_in_threadpool(
                StructuralContentValidator().validate, content, extension
            )
        except DocumentError:
            return read.problem("UNREADABLE")
        read.size = len(content)
        read.content = content
        read.extension = extension
        read.sha256 = hashlib.sha256(content).hexdigest()
        if extension == "pdf":
            result = await self.extraction.run(content)
            if result.status == "EXTRACTED" and result.candidate is not None:
                read.form_a5 = result.candidate.model_dump(mode="json")
        else:
            read.sheets = await run_in_threadpool(sheet_names, content)
            read.rows = await run_in_threadpool(_rows, content)
        return read


@dataclass
class FileRead:
    item: DriveItem
    source: DriveItem | None = None
    format: str = "OTHER"
    size: int | None = None
    problem_code: FileProblem | None = None
    content: bytes | None = None
    extension: str | None = None
    sha256: str | None = None
    form_a5: dict[str, Any] | None = None
    sheets: list[str] | None = None
    rows: list[list[str]] | None = None

    def problem(self, code: FileProblem) -> FileRead:
        self.problem_code = code
        return self


def _folder_failure(failure: DriveFailure) -> CheckFailed:
    if failure.kind == "BUSY":
        return CheckFailed("DRIVE_BUSY")
    if failure.kind == "ADMIN_RESTRICTED":
        return CheckFailed("ADMIN_RESTRICTED")
    return CheckFailed("CHECK_INTERRUPTED")


async def open_folder(client: DriveClient, target: FolderTarget) -> DriveItem:
    try:
        folder = await client.get(target.folder_id, target.resource_key)
    except DriveFailure as failure:
        if failure.kind in ("NOT_FOUND", "FORBIDDEN", "NOT_DOWNLOADABLE"):
            raise CheckFailed("FOLDER_NOT_ACCESSIBLE") from failure
        raise _folder_failure(failure) from failure
    if folder.mime_type != FOLDER_MIME:
        raise CheckFailed("FILE_NOT_FOLDER")
    if folder.trashed:
        raise CheckFailed("FOLDER_TRASHED")
    if not folder.can_list_children:
        raise CheckFailed("CONTENT_NOT_LISTABLE")
    return folder


async def list_children(client: DriveClient, folder: DriveItem) -> list[DriveItem]:
    items: list[DriveItem] = []
    token: str | None = None
    while True:
        try:
            page, token = await client.children(folder, token)
        except DriveFailure as failure:
            if failure.kind in ("NOT_FOUND", "FORBIDDEN", "NOT_DOWNLOADABLE"):
                raise CheckFailed("CONTENT_NOT_LISTABLE") from failure
            raise _folder_failure(failure) from failure
        items.extend(item for item in page if not item.trashed)
        if len(items) > MAX_ITEMS:
            raise CheckFailed("CONTENT_NOT_LISTABLE")
        if not token:
            return items


def _rows(content: bytes) -> list[list[str]]:
    try:
        return workbook.rows(content)
    except ValueError, KeyError, SyntaxError, zipfile.BadZipFile:
        # Validated, yet unexpected inside: no text to find a Vendor in.
        return []


def _role(read: FileRead) -> str:
    return (
        guess_role(read.item.name, read.format, read.form_a5 is not None)  # pyright: ignore[reportArgumentType]
        if read.problem_code is None
        else _role_of_unread(read.item.name, read.format)
    )


def _short(vendor: str | None) -> str | None:
    # The page shows at most 200 characters of a Vendor name.
    return (vendor.strip()[:200].strip() or None) if vendor else None


def _form_a5_vendor(read: FileRead, present: service.Presence) -> str | None:
    name = ((read.form_a5 or {}).get("vendor_name") or "").strip()
    return _short(match_known(name, present.vendor_names)) if name else None


def _answer(
    reads: list[FileRead],
    present: service.Presence,
    changes: dict[str, str],
    bid_vendors: dict[str, str | None],
) -> tuple[list[dict[str, Any]], list[KeptFile]]:
    """FolderFile entries with their candidates, and the bytes to keep."""
    seen: set[str] = set()
    files: list[dict[str, Any]] = []
    kept: list[KeptFile] = []
    for read in reads:
        item = read.item
        role = _role(read)
        vendor: str | None = None
        if role == "FORM_A5":
            vendor = _form_a5_vendor(read, present)
        elif role == "VENDOR_BID":
            vendor = bid_vendors.get(item.id)
        problem = read.problem_code
        if problem is None and read.sha256 in seen:
            problem = "DUPLICATE"
        if read.sha256 is not None:
            seen.add(read.sha256)
        if problem is None and role == "OTHER":
            problem = "NOT_INPUT"
        entry: dict[str, Any] = {
            "id": item.id,
            "name": item.name,
            "format": read.format,
            "byte_size": read.size,
            "version": (read.source or item).version,
            "role": role,
            "vendor_name": vendor,
            "problem": problem,
            "already_present": present.present(role, vendor, read.sha256),
            "source_url": None,
        }
        if item.id in changes:
            entry["change"] = changes[item.id]
        if read.sheets is not None:
            entry["sheets"] = read.sheets
        if role == "FORM_A5":
            entry["form_a5"] = read.form_a5
        if problem is None and read.content is not None and read.extension:
            kept.append(
                KeptFile(
                    len(files),
                    read.extension,
                    CONTENT_TYPES[read.extension],
                    read.content,
                )
            )
        files.append(entry)
    return files, kept


def _role_of_unread(name: str, file_format: str) -> str:
    """A file that could not be read still shows what its name says it is."""
    if file_format in ("PDF", "XLSX", "GOOGLE_SHEET"):
        return guess_role(name, file_format, False)  # pyright: ignore[reportArgumentType]
    return "OTHER"


def sheet_names(content: bytes) -> list[str]:
    """Sheet names in workbook order, from an XLSX already validated."""
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        workbook = ElementTree.fromstring(archive.read("xl/workbook.xml"))
    sheets = workbook.find(f"{{{SHEET_NS}}}sheets")
    if sheets is None:
        return []
    return [
        (sheet.get("name") or "")[:200]
        for sheet in sheets
        if (sheet.get("name") or "").strip()
    ]
