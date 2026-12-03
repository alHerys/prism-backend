"""OE Historis from a Google Drive folder (DEC-027), without a Pengadaan.

The folder is read with the Folder Pengadaan check (`app.modules.drive`):
the same link rules, progress, Batal, time limit, Google Sheets export and
file validation. Only the folder's own files are read. Every workbook goes to
the spreadsheet reader (§22), which says whether it is an OE, whatever its
name; its reading is kept, so the preview opens it without asking the AI
again. A workbook the reader could not read is still an OE when its name says
so. With external AI off, only a workbook whose name makes it an OE is
downloaded. Every other file is "Tidak dipakai". An OE whose contents are in
Bank Data OE already is `already_present` ("Sudah ada"); a second copy of the
same contents in the folder is `DUPLICATE` ("Berkas kembar"). The pasted link
is not kept.

Ambil berkas is all or nothing: every OE the preview takes becomes one Draft
OE Historis, from the bytes PRISM kept and the table the browser chose from
their reading, as an upload is.
"""

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.modules.accounts.application.models import Account
from app.modules.documents.application.ports import OriginalFiles
from app.modules.drive.application import service as drive
from app.modules.drive.application.checks import (
    CONTENT_TYPES,
    READ_ROLES,
    Cancelled,
    CheckFailed,
    DriveChecks,
    FileRead,
    list_children,
    open_folder,
)
from app.modules.drive.contracts import DriveItem, FolderTarget, format_of
from app.modules.drive.domain.guess import guess_role
from app.modules.drive.infrastructure.tables import DriveCheckRow, DriveFileRow

from . import service
from .service import BankError, NewHistorical

SPREADSHEETS = ("XLSX", "GOOGLE_SHEET")


def start_check(db: Session, account: Account, *, failed: str | None) -> uuid.UUID:
    """Records a check: RUNNING, or FAILED at once when the link or the server
    settings already decide it (no Drive call). No link is kept."""
    row = DriveCheckRow(
        procurement_id=None,
        link=None,
        status="FAILED" if failed else "RUNNING",
        error_code=failed,
        read_count=0,
        total_count=0,
        created_by_account_id=account.id,
        created_by_name=account.name,
        finished_at=datetime.now(UTC) if failed else None,
    )
    db.add(row)
    db.flush()
    return row.id


def _check_row(db: Session, check_id: uuid.UUID, *, lock=False) -> DriveCheckRow:
    row = db.get(DriveCheckRow, check_id, with_for_update=lock)
    if row is None or row.procurement_id is not None:
        raise BankError("DRIVE_CHECK_NOT_FOUND", 404)
    return row


def read_check(db: Session, check_id: uuid.UUID) -> dict[str, Any]:
    """`RUNNING` with its progress, `FAILED` with its code, or `READY` with the
    folder and its files."""
    return drive.check_answer(db, _check_row(db, check_id))


def cancel_check(db: Session, check_id: uuid.UUID) -> None:
    row = _check_row(db, check_id)
    db.execute(
        update(DriveCheckRow)
        .where(DriveCheckRow.id == row.id, DriveCheckRow.status == "RUNNING")
        .values(status="CANCELLED", finished_at=datetime.now(UTC))
    )


# --- reading the folder ------------------------------------------------------


def _format(item: DriveItem) -> str:
    shortcut = item.shortcut
    return format_of(shortcut.target_mime_type if shortcut else item.mime_type)


def _name_role(name: str, file_format: str) -> str:
    return guess_role(name, file_format, False)  # pyright: ignore[reportArgumentType]


def _to_download(item: DriveItem, reader_on: bool) -> bool:
    """Every workbook when the spreadsheet reader says what each is; without
    it, only those whose name makes them an OE."""
    file_format = _format(item)
    return file_format in SPREADSHEETS and (
        reader_on or _name_role(item.name, file_format) == "OE"
    )


def _reader_on(checks: DriveChecks) -> bool:
    """The spreadsheet reader may read: it exists and external AI is allowed."""
    reader = checks.spreadsheet_reader
    return reader is not None and reader.external_allowed


async def read_folder(
    checks: DriveChecks, check_id: uuid.UUID, target: FolderTarget
) -> None:
    """The reading of one check; `DriveChecks.start_work` runs it."""
    client = checks.client
    if client is None:
        raise CheckFailed("CHECK_INTERRUPTED")
    folder = await open_folder(client, target)
    items = await list_children(client, folder)
    if not items:
        raise CheckFailed("FOLDER_EMPTY")
    reader_on = _reader_on(checks)
    reads = {
        read.item.id: read
        for read in await checks.read_all(
            check_id,
            client,
            [item for item in items if _to_download(item, reader_on)],
            then=checks.read_workbook,
        )
    }
    hashes = [read.sha256 for read in reads.values() if read.sha256]
    present = await checks.transaction(service.in_bank, hashes)
    files, kept = _answer(items, reads, present)
    stored = await checks.transaction(
        lambda db: drive.finish_check(
            db,
            checks.files,
            check_id,
            folder_id=folder.id,
            folder_name=folder.name,
            # No "Periksa lagi" for Bank Data OE.
            listing=[],
            files=files,
            kept=kept,
        )
    )
    if not stored:
        raise Cancelled()


def _unread(item: DriveItem) -> tuple[str, str, str]:
    """Format, role candidate and problem of a file that is not an OE."""
    file_format = _format(item)
    if file_format == "FOLDER":
        return file_format, "OTHER", "SUBFOLDER"
    if file_format == "OTHER":
        return file_format, "OTHER", "UNSUPPORTED_FORMAT"
    return file_format, _name_role(item.name, file_format), "NOT_INPUT"


def _role(read: FileRead) -> str:
    """What the reader found the workbook to be; its name when it was not read
    or could not be opened."""
    if read.problem_code is None and read.document_kind is not None:
        return READ_ROLES[read.document_kind]
    return _name_role(read.item.name, read.format)


def _answer(
    items: list[DriveItem], reads: dict[str, FileRead], present: set[str]
) -> tuple[list[dict[str, Any]], list[drive.KeptFile]]:
    """FolderFile entries in the folder's order, and the bytes to keep."""
    seen: set[str] = set()
    files: list[dict[str, Any]] = []
    kept: list[drive.KeptFile] = []
    for item in items:
        read = reads.get(item.id)
        if read is None:
            file_format, role, problem = _unread(item)
            size, version, sha256 = item.size, item.version, None
        else:
            file_format, role = read.format, _role(read)
            problem, sha256 = read.problem_code, read.sha256
            size, version = read.size, (read.source or item).version
            if problem is None and file_format not in SPREADSHEETS:
                # A shortcut whose target is no workbook after all.
                role, problem = "OTHER", "NOT_INPUT"
            if problem is None and sha256 in seen:
                problem = "DUPLICATE"
            if sha256 is not None:
                seen.add(sha256)
            if problem is None and role == "OTHER":
                # Unread, nothing says what it is; read, it is none of them.
                problem = "NOT_READ" if read.not_read else "NOT_INPUT"
        entry: dict[str, Any] = {
            "id": item.id,
            "name": item.name,
            "format": file_format,
            "byte_size": size,
            "version": version,
            "role": role,
            "vendor_name": None,
            "problem": problem,
            "already_present": problem is None and sha256 in present,
            "source_url": None,
        }
        if read is not None and read.not_read:
            entry["not_read"] = True
        if read is not None and read.sheets is not None:
            entry["sheets"] = read.sheets
        if (
            problem is None
            and role == "OE"
            and read is not None
            and read.content is not None
        ):
            assert read.extension is not None
            kept.append(
                drive.KeptFile(
                    len(files),
                    read.extension,
                    CONTENT_TYPES[read.extension],
                    read.content,
                )
            )
        files.append(entry)
    return files, kept


# --- Ambil berkas --------------------------------------------------------------


@dataclass(frozen=True)
class Reading:
    """The browser's reading of one taken OE: the Drive file ID the preview
    shows, the SHA-256 of the bytes it holds, and the OE table it chose."""

    file_id: str
    sha256: str
    sheet: dict[str, Any]


def taken_files(files: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """What the preview takes (the frontend's `historicalFolderPreview`):
    every readable OE workbook not in Bank Data OE yet."""
    return [
        file
        for file in files
        if file["role"] == "OE"
        and file["problem"] is None
        and file["format"] in SPREADSHEETS
        and not file["already_present"]
    ]


def _stored_name(name: str, extension: str) -> str:
    """A Drive name as a file name: Drive allows slashes and needs no
    extension; it ends in the extension of the bytes kept (a Google Sheet's
    export is an XLSX)."""
    clean = "".join("-" if c in "/\\" else c for c in name if c.isprintable())
    stem = clean.strip()
    for known in (".xlsx", ".xlsm", ".xls"):
        if stem.lower().endswith(known):
            stem = stem[: -len(known)]
            break
    return (stem.strip() or "OE")[:250] + "." + extension


def take(
    db: Session,
    account: Account,
    files_store: OriginalFiles,
    check_id: uuid.UUID,
    readings: list[Reading],
) -> list[uuid.UUID]:
    """Takes every OE of the preview, each as one Draft OE Historis, in one
    transaction. The readings name exactly those files, read from the bytes
    PRISM kept."""
    check = _check_row(db, check_id, lock=True)
    if check.status != "READY":
        raise BankError("DRIVE_CHECK_NOT_READY", 409)
    taken = taken_files(check.files or [])
    if not taken:
        raise BankError("NOTHING_TO_TAKE")
    by_id = {reading.file_id: reading for reading in readings}
    if len(by_id) != len(readings) or by_id.keys() != {f["id"] for f in taken}:
        raise BankError("DRIVE_TAKE_MISMATCH")
    stored = {
        row.drive_file_id: row
        for row in db.scalars(
            select(DriveFileRow).where(DriveFileRow.check_id == check.id)
        )
    }
    drafts = []
    for file in taken:
        reading = by_id[file["id"]]
        kept = stored.get(file["id"])
        if kept is None:
            raise BankError("DRIVE_CHECK_NOT_READY", 409)
        if kept.sha256 != reading.sha256.lower():
            raise BankError("DRIVE_FILE_MISMATCH", 409)
        _, content = drive.read_file(db, files_store, kept.id)
        drafts.append(
            NewHistorical(
                filename=_stored_name(file["name"], kept.extension),
                content_type=CONTENT_TYPES[kept.extension],
                content=content,
                sheet=reading.sheet,
            )
        )
    return service.take_from_folder(db, account, files_store, drafts)
