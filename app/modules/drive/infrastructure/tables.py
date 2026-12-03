"""Folder Pengadaan checks, the files PRISM downloaded, pengambilan (review
batches), and the folder each Pengadaan is linked to.

Downloaded bytes live in the original-file storage under `drive/<uuid>/…`; a
row here never changes its file. A check keeps its whole answer so the review
batch and "Periksa lagi" can be read again after a restart.
"""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base

CHECK_STATUSES = ("LISTED", "RUNNING", "READY", "FAILED", "CANCELLED")
ITEM_ROLES = ("OE", "FORM_A5", "VENDOR_BID")


def _one_of(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN (" + ", ".join(f"'{v}'" for v in values) + ")"


class DriveCheckRow(Base):
    """One "Periksa folder" of one Pengadaan, or of OE Historis for Bank Data
    OE: no Pengadaan, and the pasted link is not kept. A check of a Pengadaan
    is LISTED until the Evaluator chooses its files, then RUNNING again. `read_count`/
    `total_count` and `heartbeat_at` move while it runs, so any server process
    can report its progress and tell a check whose process died."""

    __tablename__ = "drive_checks"
    __table_args__ = (
        CheckConstraint(_one_of("status", CHECK_STATUSES), name="status"),
        CheckConstraint(
            "(status = 'FAILED') = (error_code IS NOT NULL)", name="error_code"
        ),
        CheckConstraint("read_count >= 0 AND total_count >= 0", name="progress"),
        CheckConstraint(
            "(procurement_id IS NULL) = (link IS NULL) AND "
            "(procurement_id IS NOT NULL OR since_take_id IS NULL)",
            name="scope",
        ),
        Index("ix_drive_checks_procurement_id", "procurement_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    # None for a check of OE Historis.
    procurement_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("procurements.id", ondelete="RESTRICT")
    )
    link: Mapped[str | None] = mapped_column(String(2000))
    # "Periksa lagi": only files new or changed since this pengambilan.
    since_take_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    status: Mapped[str] = mapped_column(String(16))
    error_code: Mapped[str | None] = mapped_column(String(40))
    read_count: Mapped[int] = mapped_column(Integer, default=0)
    total_count: Mapped[int] = mapped_column(Integer, default=0)
    folder_id: Mapped[str | None] = mapped_column(String(200))
    folder_name: Mapped[str | None] = mapped_column(String(1000))
    # Every item of the folder then, `[{id, version, state}]`, for a later
    # "Periksa lagi"; `state` (READ, NOT_READ, NOT_CHOSEN) is absent on an
    # item that cannot be read and on checks older than the choice of files.
    listing: Mapped[list[Any] | None] = mapped_column(JSONB)
    # A Folder Pengadaan listed before the Evaluator chooses (LISTED): each
    # item as Drive gave it, whether it can be read, what "Periksa lagi"
    # found, and whether it starts chosen.
    items: Mapped[list[Any] | None] = mapped_column(JSONB)
    # While files are read: the state of each chosen file, for the pop-up.
    reading: Mapped[list[Any] | None] = mapped_column(JSONB)
    # The FolderFile list answered (§19.1), `source_url` included.
    files: Mapped[list[Any] | None] = mapped_column(JSONB)
    created_by_account_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("accounts.id", ondelete="RESTRICT")
    )
    created_by_name: Mapped[str] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.clock_timestamp()
    )
    heartbeat_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.clock_timestamp()
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class DriveFileRow(Base):
    """A folder file PRISM downloaded and kept, served at `source_url`."""

    __tablename__ = "drive_files"
    __table_args__ = (
        CheckConstraint("byte_size > 0", name="byte_size"),
        CheckConstraint("sha256 ~ '^[0-9a-f]{64}$'", name="sha256"),
        CheckConstraint(
            _one_of("extension", ("pdf", "xlsx", "xlsm", "xls")), name="extension"
        ),
        Index("ix_drive_files_check_id", "check_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    check_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("drive_checks.id", ondelete="RESTRICT")
    )
    # None for a file of OE Historis.
    procurement_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("procurements.id", ondelete="RESTRICT")
    )
    # Drive's file ID; opaque text from Google.
    drive_file_id: Mapped[str] = mapped_column(String(200))
    version: Mapped[str] = mapped_column(String(40))
    name: Mapped[str] = mapped_column(String(1000))
    extension: Mapped[str] = mapped_column(String(8))
    content_type: Mapped[str] = mapped_column(String(100))
    byte_size: Mapped[int] = mapped_column(BigInteger)
    sha256: Mapped[str] = mapped_column(String(64))
    storage_key: Mapped[str] = mapped_column(String(300), unique=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.clock_timestamp()
    )


class DriveTakeRow(Base):
    """One pengambilan: the files of one check taken into one review batch."""

    __tablename__ = "drive_takes"
    __table_args__ = (
        UniqueConstraint("check_id"),
        Index("ix_drive_takes_procurement_id", "procurement_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    procurement_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("procurements.id", ondelete="RESTRICT")
    )
    check_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("drive_checks.id", ondelete="RESTRICT")
    )
    link: Mapped[str] = mapped_column(String(2000))
    folder_id: Mapped[str] = mapped_column(String(200))
    folder_name: Mapped[str] = mapped_column(String(1000))
    created_by_account_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("accounts.id", ondelete="RESTRICT")
    )
    created_by_name: Mapped[str] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.clock_timestamp()
    )


class DriveTakeItemRow(Base):
    """A file of a pengambilan. It is done once the document saved from it is
    confirmed, or skipped with "Lewati dokumen"."""

    __tablename__ = "drive_take_items"
    __table_args__ = (
        CheckConstraint(_one_of("role", ITEM_ROLES), name="role"),
        CheckConstraint("(role = 'OE') = (vendor IS NULL)", name="vendor_by_role"),
        UniqueConstraint("document_id"),
    )

    take_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("drive_takes.id", ondelete="RESTRICT"), primary_key=True
    )
    drive_file_id: Mapped[str] = mapped_column(String(200), primary_key=True)
    position: Mapped[int] = mapped_column(Integer)
    role: Mapped[str] = mapped_column(String(16))
    # The Vendor card it came from, as the preview named it.
    vendor: Mapped[str | None] = mapped_column(String(300))
    file_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("drive_files.id", ondelete="RESTRICT")
    )
    document_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("documents.id", ondelete="RESTRICT")
    )
    skipped_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    skipped_by_account_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("accounts.id", ondelete="RESTRICT")
    )


class DriveFolderLinkRow(Base):
    """The Folder Pengadaan a Pengadaan took files from; "Periksa lagi" reads it."""

    __tablename__ = "drive_folder_links"
    __table_args__ = (Index("ix_drive_folder_links_folder_id", "folder_id"),)

    procurement_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("procurements.id", ondelete="RESTRICT"), primary_key=True
    )
    link: Mapped[str] = mapped_column(Text)
    folder_id: Mapped[str] = mapped_column(String(200))
    folder_name: Mapped[str] = mapped_column(String(1000))
    last_take_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("drive_takes.id", ondelete="RESTRICT")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.clock_timestamp()
    )
