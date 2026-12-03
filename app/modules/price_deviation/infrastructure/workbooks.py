"""Opening an OE or Rincian Penawaran workbook, whatever its format.

`read_workbook` takes the bytes of an .xlsx, .xlsm or .xls and gives every
worksheet with its cells that hold something (`WorkbookSheet`). The format is
told by the first bytes, not the file name: an OLE compound file is Excel
97-2003 (`xls_parser`), anything else goes to the OOXML reader, whose
validator refuses what is not a workbook.
"""

from ...documents.infrastructure.validation import OLE_SIGNATURE
from .parser_limits import ParserLimits
from .xls_parser import xls_workbook
from .xlsx_parser import DeterministicWorkbookParser, WorkbookSheet


def read_workbook(
    content: bytes, limits: ParserLimits | None = None
) -> tuple[WorkbookSheet, ...]:
    """Raises the structural validator's DocumentError for a file that is not
    a workbook it accepts, and WorkbookParseError for a part that cannot be
    read after that."""
    if content.startswith(OLE_SIGNATURE):
        return xls_workbook(content, limits)
    return DeterministicWorkbookParser(limits).workbook(content)
