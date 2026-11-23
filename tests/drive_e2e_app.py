"""The backend for the frontend's server suite, with a pretend Google Drive.

Only `compose.drive-test.yaml` starts it: that file mounts `tests/` and the
frontend's synthetic files into the container. The image never contains
`tests/`, so no build of PRISM can answer Drive links from here.
"""

import os
from pathlib import Path

from app.main import create_app as create_prism
from app.modules.drive.contracts import PDF_MIME, XLSX_MIME
from app.modules.extraction.contracts import (
    Evidence,
    ExtractionFailed,
    FormA5Candidate,
    ProviderOutput,
)
from tests.drive_fake import FakeDrive

FILES = Path(os.environ.get("PRISM_E2E_FILES", "/app/e2e-files"))
# https://drive.google.com/drive/folders/uji-e2e-dermaga
FOLDER = "uji-e2e-dermaga"


def drive() -> FakeDrive:
    fake = FakeDrive(page_size=100)
    fake.folder(FOLDER, "Perbaikan Dermaga Uji E2E")
    for file_id, name, mime in (
        ("uji-e2e-oe", "OE-Perbaikan-Dermaga.xlsx", XLSX_MIME),
        ("uji-e2e-a5", "Form-A5-Karang-Bahari-Wiratama.pdf", PDF_MIME),
        ("uji-e2e-bid", "Penawaran-Karang-Bahari-Wiratama.xlsx", XLSX_MIME),
    ):
        fake.file(FOLDER, file_id, name, mime, (FILES / name).read_bytes())
    fake.file(FOLDER, "uji-e2e-notes", "Notulen rapat.docx", "application/msword", b"-")
    return fake


# The Vendor the stand-in reader finds on the synthetic Form A5. The local
# reader cannot read that layout, and a file name is never a Vendor.
VENDOR = "Karang Bahari Wiratama"


def _figure(value: str, quote: str) -> Evidence:
    return Evidence(value=value, quote=quote, page=1)


class FolderFormA5Reader:
    """Reads the folder's Form A5 as Gemini would: its Vendor and the figures
    the flow then checks (VENDORS[0] of server-flow.spec.ts)."""

    name = "local"

    async def extract(self, content: bytes) -> ProviderOutput:
        if content != (FILES / "Form-A5-Karang-Bahari-Wiratama.pdf").read_bytes():
            raise ExtractionFailed("UNSUPPORTED_LAYOUT")
        return ProviderOutput(
            candidate=FormA5Candidate(
                vendor_name=VENDOR,
                vendor_quote=VENDOR,
                hpb=_figure("1200000000", "1.200.000.000"),
                hpj=_figure("800000000", "800.000.000"),
                knb=_figure("50000000", "50.000.000"),
                tkdn_barang=_figure("0.3", "30%"),
                tkdn_jasa=_figure("0.4", "40%"),
            )
        )


def create_app():
    return create_prism(drive_client=drive(), form_a5_provider=FolderFormA5Reader())
