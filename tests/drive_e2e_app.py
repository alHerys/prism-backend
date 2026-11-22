"""The backend for the frontend's server suite, with a pretend Google Drive.

Only `compose.drive-test.yaml` starts it: that file mounts `tests/` and the
frontend's synthetic files into the container. The image never contains
`tests/`, so no build of PRISM can answer Drive links from here.
"""

import os
from pathlib import Path

from app.main import create_app as create_prism
from app.modules.drive.contracts import PDF_MIME, XLSX_MIME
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


def create_app():
    return create_prism(drive_client=drive())
