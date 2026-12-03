"""Candidates for what a folder file is and whose it is.

These are the simplest rules that follow from a file name and what was already
read from the file. Every result is a candidate the Evaluator sees on the
preview and corrects on the review page; none of it is a business rule.

- A PDF is a Form A5 when the reader got a Form A5 out of it, or when its name
  says "A5". Any other PDF is not an input.
- An XLSX or Google Sheet of a Folder Pengadaan is what the spreadsheet reader
  found it to be (`checks`). Only when the reader was not asked or failed on it
  is it a Rincian Penawaran when its name says "penawaran" or "rincian", else
  an OE when its name says "OE" or "owner estimate"; any other workbook is not
  an input.
- A Form A5's Vendor is the name the reader found on it; without one it has no
  Vendor. A file name is never a Vendor: it can be anything.
- A Rincian Penawaran's Vendor is the one known Vendor (a Form A5 of the folder
  or a Vendor of the Pengadaan) a cell of the workbook names. When no known
  Vendor or more than one is named, the Vendor reader looks for it (see
  `checks`).
- Two names are the same Vendor apart from a leading "PT" or "CV", punctuation
  and letter case; the known spelling is used, so both files land on one card.
"""

import re
from collections.abc import Iterable

from ..contracts import FileFormat, FileRole

WORD = re.compile(r"[0-9A-Za-z]+")
COPY_SUFFIX = re.compile(r"\s*\(\d+\)\s*$")
EXTENSION = re.compile(r"\.(pdf|xlsx|xlsm|xls)$", re.IGNORECASE)
LEGAL_FORMS = {"pt", "cv"}


def _words(text: str) -> list[str]:
    return WORD.findall(text)


def _stem(name: str) -> str:
    return COPY_SUFFIX.sub("", EXTENSION.sub("", name.strip()))


def guess_role(name: str, file_format: FileFormat, read_form_a5: bool) -> FileRole:
    words = [word.lower() for word in _words(_stem(name))]
    if file_format == "PDF":
        return "FORM_A5" if read_form_a5 or "a5" in words else "OTHER"
    if file_format in ("XLSX", "GOOGLE_SHEET"):
        if "penawaran" in words or "rincian" in words:
            return "VENDOR_BID"
        joined = " ".join(words)
        if "oe" in words or "owner estimate" in joined:
            return "OE"
    return "OTHER"


def _identity(name: str) -> tuple[str, ...]:
    words = [word.lower() for word in _words(name)]
    if words and words[0] in LEGAL_FORMS:
        words = words[1:]
    return tuple(words)


def vendor_in_cells(cells: Iterable[str], known: Iterable[str]) -> str | None:
    """The one known Vendor a cell names, in its known spelling; None when no
    cell names one or cells name more than one."""
    by_identity: dict[tuple[str, ...], str] = {}
    for name in known:
        if _identity(name):
            by_identity.setdefault(_identity(name), name.strip())
    named = {_identity(cell) for cell in cells} & by_identity.keys()
    if len(named) != 1:
        return None
    return by_identity[named.pop()]


def match_known(name: str, known: Iterable[str]) -> str:
    identity = _identity(name)
    for candidate in known:
        if identity and _identity(candidate) == identity:
            return candidate.strip()
    return name.strip()
