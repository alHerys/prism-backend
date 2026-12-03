"""Folder Pengadaan (data-contracts §19, DEC-025): what PRISM needs from Google
Drive, behind one client seam.

The frontend never sees a Drive answer; the check maps every Drive failure to
the contract codes below. PRISM only reads: no call here changes anything on
Drive.
"""

from dataclasses import dataclass
from typing import Literal, Protocol

# Why a folder could not be checked (§19.1).
CheckError = Literal[
    "NOT_A_DRIVE_LINK",
    "FILE_NOT_FOLDER",
    "NO_FOLDER_IN_LINK",
    "FOLDER_NOT_ACCESSIBLE",
    "FOLDER_TRASHED",
    "CONTENT_NOT_LISTABLE",
    "ADMIN_RESTRICTED",
    "FOLDER_EMPTY",
    "DRIVE_BUSY",
    "CHECK_INTERRUPTED",
]
# Why one file of the folder is not taken.
FileProblem = Literal[
    "UNSUPPORTED_FORMAT",
    "TOO_LARGE",
    "UNREADABLE",
    "NOT_DOWNLOADABLE",
    "BROKEN_SHORTCUT",
    "SUBFOLDER",
    "DUPLICATE",
    "NOT_INPUT",
    "CHANGED_WHILE_READING",
    "NOT_READ",
]
FileFormat = Literal["PDF", "XLSX", "GOOGLE_SHEET", "FOLDER", "OTHER"]
FileRole = Literal["OE", "FORM_A5", "VENDOR_BID", "OTHER"]

FOLDER_MIME = "application/vnd.google-apps.folder"
SHORTCUT_MIME = "application/vnd.google-apps.shortcut"
SHEET_MIME = "application/vnd.google-apps.spreadsheet"
PDF_MIME = "application/pdf"
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
XLSM_MIME = "application/vnd.ms-excel.sheet.macroEnabled.12"
XLS_MIME = "application/vnd.ms-excel"


def format_of(mime_type: str) -> FileFormat:
    if mime_type == PDF_MIME:
        return "PDF"
    # An Excel workbook: .xlsx, .xlsm or .xls, whatever the letter case.
    if mime_type.lower() in {m.lower() for m in (XLSX_MIME, XLSM_MIME, XLS_MIME)}:
        return "XLSX"
    if mime_type == SHEET_MIME:
        return "GOOGLE_SHEET"
    if mime_type == FOLDER_MIME:
        return "FOLDER"
    return "OTHER"


def exported_name(name: str) -> str:
    """The name of a workbook with an extension: a Google Sheet's has none and
    is kept as the XLSX it was exported to. The reader tells .xls apart by
    its bytes, not its name."""
    if name.lower().endswith((".xlsx", ".xlsm", ".xls")):
        return name
    return f"{name}.xlsx"


@dataclass(frozen=True)
class Shortcut:
    target_id: str
    target_mime_type: str
    target_resource_key: str | None = None


@dataclass(frozen=True)
class DriveItem:
    """Drive's metadata of one file or folder, as far as PRISM uses it."""

    id: str
    name: str
    mime_type: str
    # None for folders, shortcuts and Google files.
    size: int | None = None
    version: str = "1"
    trashed: bool = False
    can_download: bool = True
    can_list_children: bool = False
    resource_key: str | None = None
    # The shared drive the item lives in, if any.
    drive_id: str | None = None
    shortcut: Shortcut | None = None


# What went wrong talking to Drive, before it becomes a contract code.
FailureKind = Literal[
    # 404: the item does not exist or this account cannot see it.
    "NOT_FOUND",
    # 403 without a more precise reason.
    "FORBIDDEN",
    # 403 domainPolicy and the like: the owner's Workspace admin refuses.
    "ADMIN_RESTRICTED",
    # The file's bytes cannot be downloaded or exported by this account.
    "NOT_DOWNLOADABLE",
    # The bytes (or the export) are over the limit.
    "TOO_LARGE",
    # 429, rate-limit 403 and 5xx, still failing after the retries.
    "BUSY",
    # No key, a refused key, or the token endpoint refusing it.
    "AUTH",
    # No answer: connection, DNS, timeout.
    "NETWORK",
]


class DriveFailure(Exception):
    def __init__(self, kind: FailureKind, detail: str = ""):
        # `detail` is a Drive reason code, never content, key or token.
        self.kind = kind
        self.detail = detail
        super().__init__(f"{kind} {detail}".strip())


class DriveClient(Protocol):
    """Read-only access to Google Drive. Every method raises `DriveFailure`."""

    async def get(self, file_id: str, resource_key: str | None = None) -> DriveItem: ...

    async def children(
        self, folder: DriveItem, page_token: str | None = None
    ) -> tuple[list[DriveItem], str | None]:
        """One page of the folder's direct children that are not in the trash,
        and the token of the next page."""
        ...

    async def download(self, item: DriveItem, limit: int) -> bytes:
        """The file's bytes; a Google Sheet is exported to XLSX. Raises
        `TOO_LARGE` past `limit` bytes."""
        ...


@dataclass(frozen=True)
class FolderTarget:
    """The folder a pasted link names."""

    folder_id: str
    resource_key: str | None = None
