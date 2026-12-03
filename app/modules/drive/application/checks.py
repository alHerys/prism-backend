"""Periksa folder: reads one Folder Pengadaan from Drive and answers a
FolderCheck (data-contracts §19.1).

The check runs as a task of this server process, started by the request that
asked for it; there is no queue. Its progress and its answer are written to
PostgreSQL, so any request can read them, Batal can stop it, and a check whose
process died reads as interrupted. Folder content is untrusted: names are only
shown, files are validated before anything reads them, and only the folder's
own files are read (no subfolders). A Folder Pengadaan is listed first, with
no file downloaded; only the files the Evaluator then chooses are downloaded
and read. Its workbooks go to the spreadsheet reader (§22), which says what
each is.
"""

import asyncio
import dataclasses
import hashlib
import io
import logging
import uuid
import zipfile
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass, field
from typing import Any, TypeVar

from defusedxml import ElementTree
from starlette.concurrency import run_in_threadpool

from app.core.database import Database
from app.modules.documents.application.ports import OriginalFiles
from app.modules.documents.contracts import DocumentError
from app.modules.documents.infrastructure.validation import (
    DOC_REL_NS,
    SHEET_NS,
    SPREADSHEET_TYPES,
    StructuralContentValidator,
    kept_extension,
)
from app.modules.extraction.contracts import ExtractionFailed, VendorNameFinder
from app.modules.extraction.service import FormA5Extraction
from app.modules.extraction.spreadsheet import SpreadsheetNotRead, SpreadsheetReader
from app.modules.extraction.spreadsheet.reader import Progress
from app.modules.price_deviation.contracts import WorkbookParseError
from app.modules.price_deviation.infrastructure.workbooks import read_workbook

from ..contracts import (
    FOLDER_MIME,
    SHORTCUT_MIME,
    XLSM_MIME,
    CheckError,
    DriveClient,
    DriveFailure,
    DriveItem,
    FileProblem,
    FolderTarget,
    exported_name,
    format_of,
)
from ..domain import workbook
from ..domain.guess import guess_role, match_known, vendor_in_cells
from . import service
from .service import Baseline, KeptFile, ListedItem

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
# The steps of the files being read are written at most this often.
STEP_SECONDS = 0.2
# Formats the check can read; any other item is listed but not chosen.
READABLE = ("PDF", "XLSX", "GOOGLE_SHEET")

CONTENT_TYPES = {"pdf": "application/pdf", **SPREADSHEET_TYPES}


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
    # Reads the OE and Rincian Penawaran of a Folder Pengadaan (§22); None
    # leaves every workbook to what its name says.
    spreadsheet_reader: SpreadsheetReader | None = None
    # The largest PDF and the largest workbook downloaded.
    pdf_bytes: int = 10 * 1024 * 1024
    spreadsheet_bytes: int = 50 * 1024 * 1024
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
    ) -> None:
        """Periksa folder of a Folder Pengadaan: lists the folder only."""
        self.start_work(check_id, self._list(check_id, target, baseline))

    def start_reading(
        self, check_id: uuid.UUID, chosen: service.Chosen, procurement_id: uuid.UUID
    ) -> None:
        """Reads the files the Evaluator chose from a listed folder."""
        self.start_work(check_id, self._read_chosen(check_id, chosen, procurement_id))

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

    async def _progress(
        self,
        check_id: uuid.UUID,
        read: int,
        total: int,
        files: list[dict[str, Any]] | None = None,
    ) -> None:
        if not await self.transaction(
            service.record_progress, check_id, read, total, files
        ):
            raise Cancelled()

    async def _list(
        self, check_id: uuid.UUID, target: FolderTarget, baseline: Baseline | None
    ) -> None:
        client = self.client
        if client is None:
            raise CheckFailed("CHECK_INTERRUPTED")
        folder = await open_folder(client, target)
        children = await list_children(client, folder)
        if not children:
            raise CheckFailed("FOLDER_EMPTY")
        # Shortcut targets are looked up a few at a time; nothing is downloaded.
        limit = asyncio.Semaphore(READ_AT_ONCE)

        async def listed_one(item: DriveItem) -> ListedItem:
            async with limit:
                return await _listed(client, item, baseline)

        listed = list(await asyncio.gather(*(listed_one(item) for item in children)))
        stored = await self.transaction(
            lambda db: service.finish_listing(
                db, check_id, folder_id=folder.id, folder_name=folder.name, items=listed
            )
        )
        if not stored:
            raise Cancelled()

    async def _read_chosen(
        self, check_id: uuid.UUID, chosen: service.Chosen, procurement_id: uuid.UUID
    ) -> None:
        client = self.client
        if client is None:
            raise CheckFailed("CHECK_INTERRUPTED")
        by_id = {listed.item.id: listed for listed in chosen.items}
        to_read = [by_id[file_id].item for file_id in chosen.file_ids]

        earlier = await self.transaction(service.earlier_readings, procurement_id)
        reads = await self.read_all(
            check_id,
            client,
            to_read,
            then=self.read_workbook,
            earlier=earlier,
            each_file=True,
        )
        changes = {
            read.item.id: by_id[read.item.id].before
            for read in reads
            if by_id[read.item.id].before in ("NEW", "CHANGED")
        }
        present = await self.transaction(service.presence, procurement_id)
        # Coba lagi: the Form A5 read earlier in this check name Vendors too.
        named = [
            entry["vendor_name"]
            for entry in chosen.files
            if entry["role"] == "FORM_A5" and entry.get("vendor_name")
        ]
        bid_vendors = await self._bid_vendors(reads, present, earlier, named)
        answered, kept = _answer(reads, present, changes, bid_vendors)
        files, kept = _merged(chosen, answered, kept)
        listing = _listing(chosen, reads, answered)
        stored = await self.transaction(
            lambda db: service.finish_check(
                db,
                self.files,
                check_id,
                folder_id=chosen.folder_id,
                folder_name=chosen.folder_name,
                listing=listing,
                files=files,
                kept=kept,
            )
        )
        if not stored:
            raise Cancelled()

    async def _bid_vendors(
        self,
        reads: list[FileRead],
        present: service.Presence,
        earlier: dict[str, Any] | None = None,
        named: list[str] | None = None,
    ) -> dict[str, str | None]:
        """The Vendor of each readable Rincian Penawaran, by file ID. The AI
        is not asked again about bytes it named a Vendor in before
        (`earlier`); `named` are more Vendors already known."""
        known = [
            vendor
            for read in reads
            if _role(read) == "FORM_A5" and (vendor := _form_a5_vendor(read, present))
        ]
        known += named or []
        known += present.vendor_names
        by_content: dict[str | None, str | None] = {}
        vendors: dict[str, str | None] = {}
        for read in reads:
            if _role(read) != "VENDOR_BID" or read.rows is None:
                continue
            if read.sha256 not in by_content:
                before = (earlier or {}).get(read.sha256 or "", {})
                by_content[read.sha256] = await self._bid_vendor(read, known, before)
            vendors[read.item.id] = by_content[read.sha256]
        return vendors

    async def _bid_vendor(
        self, read: FileRead, known: list[str], before: dict[str, Any]
    ) -> str | None:
        assert read.rows is not None
        vendor = vendor_in_cells((cell for row in read.rows for cell in row), known)
        if vendor is None and self.vendor_finder is not None:
            if "vendor_found" in before:
                found = before["vendor_found"]
            else:
                found = await self._find_vendor(read.rows)
            read.vendor_found = (True, found)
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
        self,
        check_id: uuid.UUID,
        client: DriveClient,
        items: list[DriveItem],
        then: Callable[[FileRead], Awaitable[None]] | None = None,
        earlier: dict[str, Any] | None = None,
        each_file: bool = False,
    ) -> list[FileRead]:
        """Reads up to READ_AT_ONCE files at the same time; the answer keeps
        the folder's order. One failure, or Batal, stops the other reads.
        `then` goes on reading a downloaded file, at most READ_AT_ONCE at the
        same time apart from the downloads; a file counts as read after it.
        With `each_file`, the state of each file is written with the progress
        (§19.1)."""
        total = len(items)
        board = Board(items)
        shown = (lambda: board.files) if each_file else (lambda: None)
        await self._progress(check_id, 0, total, shown())
        limit = asyncio.Semaphore(READ_AT_ONCE)
        # No more than the AI's own slots by default, so a reading of the
        # check never spends its deadline queueing behind another of it.
        going_on = asyncio.Semaphore(READ_AT_ONCE)
        # Progress is written one at a time, so the count never goes back.
        recording = asyncio.Lock()
        done = 0

        async def read_one(item: DriveItem) -> FileRead:
            nonlocal done
            async with limit:
                board.start(item.id)
                read = await self.read_item(
                    client,
                    item,
                    earlier,
                    step=lambda: board.step(item.id, "CHECK"),
                    refresh=each_file,
                )
            read.tell = lambda progress: board.reader(item.id, progress)
            if then is not None:
                async with going_on:
                    await then(read)
            async with recording:
                done += 1
                board.finish(item.id, read)
                await self._progress(check_id, done, total, shown())
            return read

        async def write_steps() -> None:
            # The steps between two counts, written at most a few times a second.
            while True:
                await board.changed.wait()
                board.changed.clear()
                async with recording:
                    await self.transaction(
                        service.record_progress, check_id, done, total, shown()
                    )
                await asyncio.sleep(STEP_SECONDS)

        writer = asyncio.create_task(write_steps() if each_file else asyncio.sleep(0))
        try:
            async with asyncio.TaskGroup() as group:
                tasks = [group.create_task(read_one(item)) for item in items]
        except ExceptionGroup as failed:
            raise failed.exceptions[0] from None
        finally:
            writer.cancel()
            await asyncio.gather(writer, return_exceptions=True)
        return [task.result() for task in tasks]

    async def read_workbook(self, read: FileRead) -> None:
        """Folder Pengadaan: the spreadsheet reader reads a workbook that
        opened, and what it found the file to be replaces what its name says.
        Its reading is kept (§22.7), so the review opens it without reading
        again. A reading that fails leaves that file unread, and only that
        file; with external AI off the name still places it."""
        reader = self.spreadsheet_reader
        if (
            reader is None
            or read.problem_code is not None
            or read.extension not in SPREADSHEET_TYPES
            or read.content is None
        ):
            return
        try:
            reading = await reader.read(
                read.content, exported_name(read.item.name), progress=read.tell
            )
        except SpreadsheetNotRead:
            read.not_read = True
        except DocumentError as error:
            if error.code != "SPREADSHEET_READING_DISABLED":
                # Validated, yet the reader cannot open it.
                read.problem("UNREADABLE")
        else:
            read.document_kind = reading.document_kind

    async def read_item(
        self,
        client: DriveClient,
        item: DriveItem,
        earlier: dict[str, Any] | None = None,
        step: Callable[[], None] | None = None,
        refresh: bool = False,
    ) -> FileRead:
        """Downloads, validates and reads one file. `earlier` holds what was
        read before, by SHA-256: a Form A5 read from the same bytes is not
        read again; `step` hears that a PDF's bytes are in and
        the file itself is being read; `refresh` asks Drive for the item again
        first, as it was listed before the Evaluator chose it."""
        if refresh:
            # Listed a while ago: Drive says again what the file is now.
            try:
                item = await client.get(item.id, item.resource_key)
            except DriveFailure as failure:
                if failure.kind in ("NOT_FOUND", "FORBIDDEN"):
                    gone = FileRead(item)
                    shortcut = item.shortcut
                    gone.format = format_of(
                        shortcut.target_mime_type if shortcut else item.mime_type
                    )
                    return gone.problem("NOT_DOWNLOADABLE")
                raise _folder_failure(failure) from failure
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
        limit = self.pdf_bytes if read.format == "PDF" else self.spreadsheet_bytes
        if source.size is not None and source.size > limit:
            return read.problem("TOO_LARGE")
        if not source.can_download:
            return read.problem("NOT_DOWNLOADABLE")
        try:
            content = await client.download(source, limit)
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
        if not content or len(content) > limit:
            return read.problem("TOO_LARGE" if content else "UNREADABLE")
        extension = (
            "pdf"
            if read.format == "PDF"
            else _spreadsheet_extension(source.mime_type, content)
        )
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
            if step is not None:
                step()
            before = (earlier or {}).get(read.sha256, {})
            if "form_a5" in before:
                read.form_a5 = before["form_a5"]
            else:
                result = await self.extraction.run(content)
                if result.status == "EXTRACTED" and result.candidate is not None:
                    read.form_a5 = result.candidate.model_dump(mode="json")
            read.a5_read = True
        elif extension == "xls":
            read.sheets, read.rows = await run_in_threadpool(_xls_text, content)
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
    # What the spreadsheet reader found the workbook to be: OE, VENDOR_BID or
    # NOT_INPUT; None when it was not asked.
    document_kind: str | None = None
    # The spreadsheet reader failed on it.
    not_read: bool = False
    # Hears the spreadsheet reader's steps, for the progress of the check.
    tell: Callable[[Progress], None] | None = None
    # The Form A5 reader read it (`form_a5` is its answer, None when nothing
    # was found).
    a5_read: bool = False
    # The AI was asked for its Vendor: (True, what it named).
    vendor_found: tuple[bool, str | None] | None = None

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


def _spreadsheet_extension(mime_type: str, content: bytes) -> str:
    """How a workbook is kept: by its first bytes, and .xlsm when Drive says
    it is a macro workbook (a Google Sheet is exported as XLSX)."""
    macros = mime_type.lower() == XLSM_MIME.lower()
    return kept_extension(content, "xlsm" if macros else "xlsx")


def _xls_text(content: bytes) -> tuple[list[str], list[list[str]]]:
    """The worksheet names and text rows of an .xls already validated."""
    try:
        return workbook.sheet_text(read_workbook(content))
    except DocumentError, WorkbookParseError:
        return [], []


def _rows(content: bytes) -> list[list[str]]:
    try:
        return workbook.rows(content)
    except ValueError, KeyError, SyntaxError, zipfile.BadZipFile:
        # Validated, yet unexpected inside: no text to find a Vendor in.
        return []


# The role of a workbook by what the spreadsheet reader found it to be.
READ_ROLES = {"OE": "OE", "VENDOR_BID": "VENDOR_BID", "NOT_INPUT": "OTHER"}


def _role(read: FileRead) -> str:
    if read.problem_code is not None:
        return _role_of_unread(read.item.name, read.format)
    if read.document_kind is not None:
        return READ_ROLES[read.document_kind]
    return guess_role(read.item.name, read.format, read.form_a5 is not None)  # pyright: ignore[reportArgumentType]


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
        if problem is None:
            problem = _no_input(read, role)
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
        if read.not_read:
            entry["not_read"] = True
        if read.sheets is not None:
            entry["sheets"] = read.sheets
        if role == "FORM_A5":
            entry["form_a5"] = read.form_a5
        # A workbook read and found to be none of them is kept too, unserved:
        # its reading stays with it, so choosing it again costs nothing.
        read_not_input = problem == "NOT_INPUT" and read.document_kind is not None
        if (
            (problem is None or read_not_input)
            and read.content is not None
            and read.extension
        ):
            kept.append(
                KeptFile(
                    len(files),
                    read.extension,
                    CONTENT_TYPES[read.extension],
                    read.content,
                    served=problem is None,
                )
            )
        files.append(entry)
    return files, kept


def _no_input(read: FileRead, role: str) -> FileProblem | None:
    """Unread, nothing says what it is; read, it is none of them."""
    if role != "OTHER":
        return None
    return "NOT_READ" if read.not_read else "NOT_INPUT"


def _role_of_unread(name: str, file_format: str) -> str:
    """A file that could not be read still shows what its name says it is."""
    if file_format in ("PDF", "XLSX", "GOOGLE_SHEET"):
        return guess_role(name, file_format, False)  # pyright: ignore[reportArgumentType]
    return "OTHER"


def sheet_names(content: bytes) -> list[str]:
    """Worksheet names in workbook order, from an XLSX already validated;
    chart and macro sheets, never read, are left out."""
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        workbook = ElementTree.fromstring(archive.read("xl/workbook.xml"))
        relations = ElementTree.fromstring(archive.read("xl/_rels/workbook.xml.rels"))
    worksheets = {
        relation.get("Id")
        for relation in relations
        if relation.get("Type") == f"{DOC_REL_NS}/worksheet"
    }
    sheets = workbook.find(f"{{{SHEET_NS}}}sheets")
    if sheets is None:
        return []
    return [
        (sheet.get("name") or "")[:200]
        for sheet in sheets
        if (sheet.get("name") or "").strip()
        and sheet.get(f"{{{DOC_REL_NS}}}id") in worksheets
    ]


# --- choosing the files ---------------------------------------------------------


async def _listed(
    client: DriveClient, item: DriveItem, baseline: Baseline | None
) -> ListedItem:
    """One item of the folder as the choice shows it. A shortcut's target is
    looked up (no download), so its format and version are its target's."""
    version: str | None = item.version
    mime_type = item.mime_type
    if item.shortcut is not None:
        mime_type = item.shortcut.target_mime_type
        try:
            target = await client.get(
                item.shortcut.target_id, item.shortcut.target_resource_key
            )
        except DriveFailure as failure:
            if failure.kind not in ("NOT_FOUND", "FORBIDDEN"):
                raise _folder_failure(failure) from failure
            # A broken shortcut is found out when it is read.
            version = None
        else:
            mime_type = target.mime_type
            version = target.version
    file_format = "FOLDER" if mime_type == FOLDER_MIME else format_of(mime_type)
    readable = file_format in READABLE
    # An item the check cannot read has no tag: it is never chosen.
    before = None
    if baseline is not None and readable:
        before = baseline.before(item.id, version)
    chosen = readable and before in (None, "NEW", "CHANGED", "NOT_READ")
    return ListedItem(
        item=item,
        format=file_format,
        version=version or item.version,
        readable=readable,
        before=before,
        chosen=chosen,
    )


def _merged(
    chosen: service.Chosen, answered: list[dict[str, Any]], kept: list[KeptFile]
) -> tuple[list[dict[str, Any]], list[KeptFile]]:
    """The answer: the files read now, and those read before in this check
    (Coba lagi reads some again), in the folder's order."""
    now = {entry["id"]: entry for entry in answered}
    before = {entry["id"]: entry for entry in chosen.files}
    files = [
        now.get(listed.item.id) or before[listed.item.id]
        for listed in chosen.items
        if listed.item.id in now or listed.item.id in before
    ]
    position = {entry["id"]: index for index, entry in enumerate(files)}
    return files, [
        dataclasses.replace(entry, index=position[answered[entry.index]["id"]])
        for entry in kept
    ]


def _listing(
    chosen: service.Chosen, reads: list[FileRead], answered: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """What a later "Periksa lagi" compares with: every item of the folder,
    its version, and whether it was read, could not be read, or was not
    chosen."""
    read_now = {
        entry["id"]: (read, entry) for read, entry in zip(reads, answered, strict=True)
    }
    earlier = {entry["id"]: entry for entry in chosen.listing}
    listing: list[dict[str, Any]] = []
    for listed in chosen.items:
        item_id = listed.item.id
        if item_id in read_now:
            read, entry = read_now[item_id]
            version = (read.source or read.item).version
            state = "NOT_READ" if service.failed(entry) else "READ"
            kept: dict[str, Any] = {"id": item_id, "version": version, "state": state}
            # What the readers said, so that choosing it again asks none again.
            if read.sha256 is not None and (read.a5_read or read.vendor_found):
                kept["sha256"] = read.sha256
                if read.a5_read:
                    kept["form_a5"] = read.form_a5
                if read.vendor_found:
                    kept["vendor_found"] = read.vendor_found[1]
            listing.append(kept)
        elif item_id in earlier:
            listing.append(earlier[item_id])
        elif not listed.readable:
            listing.append({"id": item_id, "version": listed.version})
        else:
            state = "READ" if listed.before == "READ" else "NOT_CHOSEN"
            listing.append({"id": item_id, "version": listed.version, "state": state})
    return listing


class Board:
    """The state of each file of a reading, for the pop-up (§19.1): WAITING,
    READING with the step under way, or DONE with what it was found to be.
    Never any content of a file."""

    def __init__(self, items: list[DriveItem]):
        self._files: dict[str, dict[str, Any]] = {
            item.id: {"id": item.id, "name": item.name, "state": "WAITING"}
            for item in items
        }
        self.changed = asyncio.Event()

    @property
    def files(self) -> list[dict[str, Any]]:
        return [dict(entry) for entry in self._files.values()]

    def _set(self, file_id: str, **values: Any) -> None:
        self._files[file_id] = {
            "id": file_id,
            "name": self._files[file_id]["name"],
            **values,
        }
        self.changed.set()

    def start(self, file_id: str) -> None:
        self._set(file_id, state="READING", step=None)

    def step(self, file_id: str, step: str) -> None:
        self._set(file_id, state="READING", step=step)

    def reader(self, file_id: str, progress: Progress) -> None:
        self._set(
            file_id,
            state="READING",
            step=progress.step,
            done=progress.done,
            parts=progress.parts,
            seconds=progress.seconds,
        )

    def finish(self, file_id: str, read: FileRead) -> None:
        role = _role(read)
        # A file the same as another shows as DUPLICATE in the answer only.
        entry = {"role": role, "problem": read.problem_code or _no_input(read, role)}
        if read.not_read:
            entry["not_read"] = True
        self._set(file_id, state="DONE", **entry)
