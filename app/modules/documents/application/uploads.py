"""Stored uploads: a file the browser sends in small parts, kept once by the
server and named by later steps (data-contracts §23).

Nothing about an upload lives in a process: its state is a row, and each part
is a file in the original-file storage until the last one is in. So any server
process may take any part. A row lock orders the parts of one upload; the
request that brings the last part joins the file, checks its size and
SHA-256, runs the checks its upload runs, keeps it whole and deletes the
parts. A refused file is not kept, and its code answers the same part sent
again. A later step names a whole upload instead of sending the file
(`take`): its row is locked and touched before the file is read. Uploads no
step has named for the set hours are deleted, with their parts and file; the
readings they held start their own hours then (migration 0017). Logs carry no
file content and no file name.
"""

import hashlib
import itertools
import logging
import math
import tempfile
import time
import uuid
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import timedelta
from typing import Final, Literal

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.core import periodic
from app.core.database import Database, DatabaseNotConfigured
from app.modules.accounts.application.models import Account

from ..contracts import DocumentError
from ..infrastructure.original_files import upload_key, upload_part_key
from ..infrastructure.tables import StoredUploadPartRow, StoredUploadRow
from ..infrastructure.validation import (
    PDF_MIME,
    SPREADSHEET_TYPES,
    StructuralContentValidator,
    kept_extension,
)
from .ports import OriginalFiles, StorageUnavailable

logger = logging.getLogger("app.documents.uploads")

# What a stored upload holds; a step names the kind it takes.
UploadKind = Literal["SPREADSHEET", "PDF"]
SPREADSHEET: Final = "SPREADSHEET"
PDF: Final = "PDF"
RECEIVING, COMPLETE, FAILED = "RECEIVING", "COMPLETE", "FAILED"
MAX_PARTS = 1024
SWEEP_SECONDS = 3600
# Parts read at once while the file is joined; each at most one part long.
JOIN_READERS = 8
PART_TYPE = "application/octet-stream"
# A step named an upload this Akun does not hold: none, another Akun's, or one
# swept. The browser sends the file again.
STORED_FILE_NOT_FOUND = "STORED_FILE_NOT_FOUND"
# The upload is still receiving parts.
STORED_FILE_INCOMPLETE = "STORED_FILE_INCOMPLETE"
# The upload holds other bytes than the browser named.
STORED_FILE_MISMATCH = "STORED_FILE_MISMATCH"


@dataclass(frozen=True)
class NewUpload:
    kind: str
    # From the file name, which is not kept: `pdf`, `xlsx`, `xlsm` or `xls`.
    extension: str
    byte_size: int
    sha256: str
    part_size: int


@dataclass(frozen=True)
class UploadState:
    id: uuid.UUID
    kind: str
    byte_size: int
    sha256: str
    part_size: int
    part_count: int
    status: str
    parts: tuple[int, ...]

    def part_length(self, number: int) -> int:
        """Bytes part `number` must have; refused beyond the announced size."""
        if not 1 <= number <= self.part_count:
            raise DocumentError("INVALID_UPLOAD_PART")
        if number < self.part_count:
            return self.part_size
        return self.byte_size - self.part_size * (self.part_count - 1)


@dataclass(frozen=True)
class StoredFile:
    """A whole upload's file as kept: what it is, and its bytes."""

    extension: str
    content_type: str
    content: bytes


def _not_found() -> DocumentError:
    return DocumentError("RESOURCE_NOT_FOUND", 404)


def _refusal(row: StoredUploadRow) -> DocumentError:
    return DocumentError(row.error_code or "UPLOAD_MISMATCH", row.error_status or 422)


def _replace(files: OriginalFiles, key: str, content: bytes, content_type: str) -> None:
    """Writes `key`, deleting what an earlier, unfinished try left there."""
    try:
        files.delete(key)
        files.put(key, content, content_type)
    except StorageUnavailable as exc:
        raise DocumentError("DOCUMENT_STORAGE_FAILED", 503) from exc


class StoredUploads:
    def __init__(
        self,
        database: Database,
        files: OriginalFiles,
        *,
        unused_hours: float,
        spreadsheet_bytes: int,
        pdf_bytes: int,
    ):
        self.database = database
        self.files = files
        self.unused_hours = unused_hours
        self.limits = {SPREADSHEET: spreadsheet_bytes, PDF: pdf_bytes}

    # --- sending ---------------------------------------------------------------

    def start(self, account: Account, new: NewUpload) -> UploadState:
        """The upload of this file for this Akun: whole already, still
        receiving with the parts held, or new."""
        if new.byte_size > self.limits[new.kind]:
            raise DocumentError("DOCUMENT_TOO_LARGE", 413)
        part_count = math.ceil(new.byte_size / new.part_size)
        if part_count > MAX_PARTS:
            raise DocumentError("INVALID_UPLOAD_REQUEST")
        same = (
            StoredUploadRow.account_id == account.id,
            StoredUploadRow.kind == new.kind,
            StoredUploadRow.sha256 == new.sha256,
            StoredUploadRow.byte_size == new.byte_size,
        )
        with self.database.transaction() as db:
            row = db.scalar(
                select(StoredUploadRow)
                .where(*same, StoredUploadRow.status == COMPLETE)
                .order_by(StoredUploadRow.created_at.desc())
                .limit(1)
                .with_for_update()
            ) or db.scalar(
                select(StoredUploadRow)
                .where(
                    *same,
                    StoredUploadRow.status == RECEIVING,
                    StoredUploadRow.part_size == new.part_size,
                )
                .order_by(StoredUploadRow.created_at.desc())
                .limit(1)
                .with_for_update()
            )
            if row is None:
                row = StoredUploadRow(
                    id=uuid.uuid4(),
                    account_id=account.id,
                    kind=new.kind,
                    status=RECEIVING,
                    byte_size=new.byte_size,
                    sha256=new.sha256,
                    part_size=new.part_size,
                    part_count=part_count,
                    extension=new.extension,
                )
                db.add(row)
                db.flush()
            else:
                row.touched_at = func.clock_timestamp()
            return self._state(db, row)

    def find(self, account: Account, upload_id: uuid.UUID) -> UploadState:
        """The upload as it stands; a refused one answers its refusal."""
        with self.database.transaction() as db:
            row = self._owned(db, account, upload_id)
            if row.status == FAILED:
                raise _refusal(row)
            return self._state(db, row)

    def put_part(
        self, account: Account, upload_id: uuid.UUID, number: int, content: bytes
    ) -> UploadState:
        """Keeps part `number` once, however often it is sent. When it makes
        the parts whole, the file is joined, checked and kept."""
        refused: DocumentError | None = None
        with self.database.transaction() as db:
            row = self._owned(db, account, upload_id, lock=True)
            if row.status == FAILED:
                raise _refusal(row)
            if row.status == COMPLETE:
                return self._state(db, row)
            state = self._state(db, row)
            if len(content) != state.part_length(number):
                raise DocumentError("INVALID_UPLOAD_PART")
            held = set(state.parts)
            if number not in held:
                _replace(
                    self.files, upload_part_key(row.id, number), content, PART_TYPE
                )
                db.add(StoredUploadPartRow(upload_id=row.id, number=number))
                held.add(number)
            row.touched_at = func.clock_timestamp()
            if len(held) < row.part_count:
                db.flush()
                return self._state(db, row)
            try:
                self._finish(row)
            except DocumentError as exc:
                if exc.status == 503:
                    # Storage failed: the parts stay, and the last one sent
                    # again joins them again.
                    raise
                refused = exc
                row.status = FAILED
                row.error_code, row.error_status = exc.code, exc.status
                logger.info(
                    "STORED_UPLOAD_REFUSED kind=%s code=%s bytes=%s",
                    row.kind,
                    exc.code,
                    row.byte_size,
                )
            db.execute(
                delete(StoredUploadPartRow).where(
                    StoredUploadPartRow.upload_id == row.id
                )
            )
            db.flush()
            state = self._state(db, row)
        self._delete_files(
            upload_part_key(row.id, n) for n in range(1, row.part_count + 1)
        )
        if refused is not None:
            raise refused
        return state

    # --- naming -----------------------------------------------------------------

    def take(
        self, account: Account, upload_id: uuid.UUID, sha256: str, kind: UploadKind
    ) -> StoredFile:
        """The file of this Akun's whole upload, for a step that names it
        (§23.5). Its row is locked and touched before the file is read, in one
        transaction, so the sweep cannot delete it meanwhile and leaves it
        for another `unused_hours`; one the sweep holds is waited for, then
        not found."""
        with self.database.transaction() as db:
            row = db.scalar(
                select(StoredUploadRow)
                .where(
                    StoredUploadRow.id == upload_id,
                    StoredUploadRow.account_id == account.id,
                )
                .with_for_update()
            )
            if row is None:
                raise DocumentError(STORED_FILE_NOT_FOUND, 404)
            if row.status == FAILED:
                raise _refusal(row)
            if row.status != COMPLETE or row.storage_key is None:
                raise DocumentError(STORED_FILE_INCOMPLETE, 409)
            if row.sha256 != sha256.lower():
                raise DocumentError(STORED_FILE_MISMATCH, 409)
            if row.kind != kind:
                raise DocumentError("UNSUPPORTED_DOCUMENT", 415)
            row.touched_at = func.clock_timestamp()
            db.flush()
            try:
                content = self.files.get(row.storage_key, row.byte_size)
            except StorageUnavailable as exc:
                raise DocumentError("DOCUMENT_STORAGE_FAILED", 503) from exc
            return StoredFile(
                extension=row.extension,
                content_type=row.content_type or "",
                content=content,
            )

    def _finish(self, row: StoredUploadRow) -> None:
        began = time.monotonic()
        content = self._join(row)
        if len(content) > self.limits[row.kind]:
            raise DocumentError("DOCUMENT_TOO_LARGE", 413)
        StructuralContentValidator().validate(content, row.extension)
        if row.kind == PDF:
            extension, content_type = "pdf", PDF_MIME
        else:
            # Kept as what it is, whatever its name says.
            extension = kept_extension(content, row.extension)
            content_type = SPREADSHEET_TYPES[extension]
        key = upload_key(row.id, extension)
        _replace(self.files, key, content, content_type)
        row.status = COMPLETE
        row.extension, row.content_type, row.storage_key = extension, content_type, key
        logger.info(
            "STORED_UPLOAD_COMPLETE kind=%s bytes=%s parts=%s seconds=%.2f",
            row.kind,
            row.byte_size,
            row.part_count,
            time.monotonic() - began,
        )

    def _join(self, row: StoredUploadRow) -> bytes:
        """The parts in order, as one file, checked against what was announced.
        They pass through a temporary file, so memory holds the whole file
        once and a few parts."""
        digest = hashlib.sha256()

        def part(number: int) -> bytes:
            return self.files.get(upload_part_key(row.id, number), row.part_size)

        try:
            with (
                tempfile.TemporaryFile() as spool,
                ThreadPoolExecutor(JOIN_READERS) as readers,
            ):
                numbers = range(1, row.part_count + 1)
                for batch in itertools.batched(numbers, JOIN_READERS, strict=False):
                    for data in readers.map(part, batch):
                        digest.update(data)
                        spool.write(data)
                size = spool.tell()
                spool.seek(0)
                content = spool.read() if size == row.byte_size else b""
        except StorageUnavailable as exc:
            raise DocumentError("DOCUMENT_STORAGE_FAILED", 503) from exc
        if size != row.byte_size or digest.hexdigest() != row.sha256:
            raise DocumentError("UPLOAD_MISMATCH")
        return content

    def _owned(
        self, db: Session, account: Account, upload_id: uuid.UUID, *, lock=False
    ) -> StoredUploadRow:
        query = select(StoredUploadRow).where(
            StoredUploadRow.id == upload_id, StoredUploadRow.account_id == account.id
        )
        row = db.scalar(query.with_for_update() if lock else query)
        if row is None:
            raise _not_found()
        return row

    def _state(self, db: Session, row: StoredUploadRow) -> UploadState:
        if row.status == COMPLETE:
            parts = tuple(range(1, row.part_count + 1))
        else:
            parts = tuple(
                db.scalars(
                    select(StoredUploadPartRow.number)
                    .where(StoredUploadPartRow.upload_id == row.id)
                    .order_by(StoredUploadPartRow.number)
                )
            )
        return UploadState(
            id=row.id,
            kind=row.kind,
            byte_size=row.byte_size,
            sha256=row.sha256,
            part_size=row.part_size,
            part_count=row.part_count,
            status=row.status,
            parts=parts,
        )

    # --- sweeping --------------------------------------------------------------

    def sweeping(self, every: float = SWEEP_SECONDS) -> AbstractAsyncContextManager:
        """Sweeps now, then after each `every` seconds while open."""
        return periodic.every(every, self.sweep)

    def sweep(self) -> None:
        """Deletes the uploads no step has named for `unused_hours`, then their
        parts and file. Never raises: a failure is logged without its text, and
        the next sweep tries again; a file left behind is logged by count."""
        upload = StoredUploadRow
        try:
            with self.database.transaction() as db:
                stale = db.execute(
                    select(
                        upload.id, upload.kind, upload.part_count, upload.storage_key
                    )
                    .where(
                        upload.touched_at
                        < func.now() - timedelta(hours=self.unused_hours)
                    )
                    .with_for_update(skip_locked=True)
                ).all()
                if stale:
                    db.execute(
                        delete(upload).where(upload.id.in_([s.id for s in stale]))
                    )
        except DatabaseNotConfigured:
            return
        except Exception as exc:
            logger.warning("STORED_UPLOADS_SWEEP_FAILED type=%s", type(exc).__name__)
            return
        if not stale:
            return
        logger.info("STORED_UPLOADS_SWEPT count=%s", len(stale))
        self._delete_files(
            key
            for upload_id, kind, part_count, storage_key in stale
            for key in (
                *(upload_part_key(upload_id, n) for n in range(1, part_count + 1)),
                # Whole, or a file an interrupted finish may have left.
                *(
                    [storage_key]
                    if storage_key
                    else [
                        upload_key(upload_id, extension)
                        for extension in (
                            ("pdf",) if kind == PDF else tuple(SPREADSHEET_TYPES)
                        )
                    ]
                ),
            )
        )

    def _delete_files(self, keys: Iterable[str]) -> None:
        left = 0
        for key in keys:
            try:
                self.files.delete(key)
            except StorageUnavailable:
                left += 1
        if left:
            logger.warning("STORED_UPLOAD_FILES_NOT_DELETED count=%s", left)
