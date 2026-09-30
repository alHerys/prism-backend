"""Provider-independent source metadata; paths and parser objects stay internal."""

from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict


class DocumentRole(StrEnum):
    FORM_A5 = "FORM_A5"
    OE = "OE"
    VENDOR_BID = "VENDOR_BID"


class StorageState(StrEnum):
    AVAILABLE = "AVAILABLE"
    CLEANED = "CLEANED"


class DocumentMetadata(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    document_id: str
    procurement_id: str
    vendor_id: str | None
    role: DocumentRole
    original_filename: str
    content_type: str
    byte_size: int
    sha256: str
    uploaded_at: datetime
    storage_state: StorageState = StorageState.AVAILABLE
    cleaned_at: datetime | None = None


class DocumentError(Exception):
    def __init__(self, code: str, status: int = 422):
        self.code = code
        self.status = status
        super().__init__(code)
