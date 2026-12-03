"""A large workbook made large by its external-link caches, as the biggest OE
files seen are: hundreds of `xl/externalLinks/externalLinkN.xml` parts, each
with its own relationships, and a `xl/workbook.xml` of a few MB of defined
names. PRISM reads none of the link parts. Every value is invented.

`linked_workbook(base, size)` adds such parts to the workbook `base` (an XLSX
from a test builder) and pads it with one stored, unread part to exactly
`size` bytes. The link caches are written once per base and reused.
"""

import functools
import io
import random
import zipfile

SHEET_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
DOC_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
LINK_TYPE = (
    "application/vnd.openxmlformats-officedocument.spreadsheetml.externalLink+xml"
)

# Entries, expanded bytes and the largest part are each over what the reader
# allowed for a whole file before (4096 entries, 50 MiB, 10 MiB per part).
LINKS = 6_000
BIG_LINK_BYTES = 12 * 1024 * 1024
DIGITS_PER_LINK = 5_600
NAMES = 110_000
# Each byte as one decimal digit, so the cached figures hardly compress.
DIGITS = bytes(ord("0") + b % 10 for b in range(256))


def _link(index: int, values: str) -> str:
    rows = "".join(
        f'<row r="{r}"><cell r="B{r}"><v>{values[at : at + 12]}</v></cell></row>'
        for r, at in enumerate(range(0, len(values), 12), start=1)
    )
    return (
        f'<externalLink xmlns="{SHEET_NS}" xmlns:r="{DOC_REL_NS}">'
        f'<externalBook r:id="rId1"><sheetNames><sheetName val="RAB {index}"/>'
        f'</sheetNames><sheetDataSet><sheetData sheetId="0">{rows}</sheetData>'
        "</sheetDataSet></externalBook></externalLink>"
    )


def _link_rels(index: int) -> str:
    return (
        f'<Relationships xmlns="{REL_NS}"><Relationship Id="rId1" '
        f'Type="{DOC_REL_NS}/externalLinkPath" '
        f'Target="file:///D:/Fiktif/OE%20Lama%20{index}.xlsx" TargetMode="External"/>'
        "</Relationships>"
    )


@functools.cache
def _with_links(base: bytes) -> bytes:
    """`base` with LINKS link parts, unpadded."""
    digits = random.Random(29)
    per_link = DIGITS_PER_LINK
    output = io.BytesIO()
    with (
        zipfile.ZipFile(io.BytesIO(base)) as source,
        zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as archive,
    ):
        names = [f"[{i}]RAB!$B${i % 500 + 1}" for i in range(1, NAMES + 1)]
        defined = "".join(
            f'<definedName name="Harga_{i}">{name}</definedName>'
            for i, name in enumerate(names)
        )
        references = "".join(
            f'<externalReference r:id="x{i}"/>' for i in range(1, LINKS + 1)
        )
        for item in source.infolist():
            data = source.read(item)
            if item.filename == "[Content_Types].xml":
                overrides = "".join(
                    f'<Override PartName="/xl/externalLinks/externalLink{i}.xml" '
                    f'ContentType="{LINK_TYPE}"/>'
                    for i in range(1, LINKS + 1)
                )
                data = data.replace(b"</Types>", f"{overrides}</Types>".encode())
            elif item.filename == "xl/_rels/workbook.xml.rels":
                relations = "".join(
                    f'<Relationship Id="x{i}" Type="{DOC_REL_NS}/externalLink" '
                    f'Target="externalLinks/externalLink{i}.xml"/>'
                    for i in range(1, LINKS + 1)
                )
                data = data.replace(
                    b"</Relationships>", f"{relations}</Relationships>".encode()
                )
            elif item.filename == "xl/workbook.xml":
                data = data.replace(
                    b"</sheets>",
                    (
                        f"</sheets><externalReferences>{references}"
                        f"</externalReferences><definedNames>{defined}</definedNames>"
                    ).encode(),
                )
            archive.writestr(item.filename, data)
        for i in range(1, LINKS + 1):
            if i == 1:
                # Large and plain: compresses to almost nothing.
                values = "100000000000" * (BIG_LINK_BYTES // 60)
            else:
                values = digits.randbytes(per_link).translate(DIGITS).decode()
            archive.writestr(f"xl/externalLinks/externalLink{i}.xml", _link(i, values))
            archive.writestr(
                f"xl/externalLinks/_rels/externalLink{i}.xml.rels", _link_rels(i)
            )
    return output.getvalue()


def linked_workbook(base: bytes, size: int) -> bytes:
    """`base` with its link caches, exactly `size` bytes long."""
    content = _with_links(base)
    name = "xl/media/image1.bin"
    padding = size - len(content) - 76 - 2 * len(name)
    assert padding >= 0, "the link caches alone are larger than the size asked"
    output = io.BytesIO(content)
    with zipfile.ZipFile(output, "a") as archive:
        archive.writestr(
            zipfile.ZipInfo(name, (2026, 12, 3, 0, 0, 0)),
            random.Random(size).randbytes(padding),
            compress_type=zipfile.ZIP_STORED,
        )
    padded = output.getvalue()
    assert len(padded) == size
    return padded
