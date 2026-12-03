"""Builds small Excel 97-2003 (.xls) workbooks for tests: BIFF8 records in an
OLE compound file. Every value is invented; no writer library is needed.

Only what the tests use is written: text, numbers (also a formula's stored
result), formatted empty cells, number formats, merged ranges, hidden rows,
columns and sheets, chart and macro sheets, a VBA project, and encryption.
"""

import struct
from dataclasses import dataclass, field

SECTOR = 512
END = 0xFFFFFFFE
FREE = 0xFFFFFFFF
FAT_SECTOR = 0xFFFFFFFD
NONE = 0xFFFFFFFF
# Streams under this size would go to the mini stream, which is not written.
STANDARD_STREAM = 4096


def _record(kind: int, data: bytes = b"") -> bytes:
    return struct.pack("<HH", kind, len(data)) + data


def _text(value: str, *, long: bool = True) -> bytes:
    encoded = value.encode("utf-16-le")
    size = struct.pack("<H", len(value)) if long else struct.pack("<B", len(value))
    return size + b"\x01" + encoded


@dataclass
class XlsSheet:
    name: str
    # (row, column) from 0: str, float or ("formula", float) for a stored result.
    cells: dict[tuple[int, int], str | float | tuple[str, float]] = field(
        default_factory=dict
    )
    # (row, column) of formatted empty cells.
    blanks: tuple[tuple[int, int], ...] = ()
    # (row, column) -> number format code of that cell.
    formats: dict[tuple[int, int], str] = field(default_factory=dict)
    # (first row, last row, first column, last column), from 0, inclusive.
    merged: tuple[tuple[int, int, int, int], ...] = ()
    hidden_rows: tuple[int, ...] = ()
    hidden_columns: tuple[int, ...] = ()
    # 0 visible, 1 hidden, 2 very hidden.
    visibility: int = 0
    # 0 worksheet, 1 macro sheet, 2 chart.
    kind: int = 0


def _workbook_stream(sheets: list[XlsSheet], *, encrypted: bool) -> bytes:
    formats = sorted({code for s in sheets for code in s.formats.values()})
    format_ids = {code: 164 + index for index, code in enumerate(formats)}
    # XF 0-15 are the default style and cell XFs; one more per number format.
    xf_of = {code: 16 + index for index, code in enumerate(formats)}

    def bof(kind: int) -> bytes:
        return _record(
            0x0809, struct.pack("<HHHHII", 0x0600, kind, 0x0DBB, 0x07CC, 0, 6)
        )

    globals_ = [bof(0x0005)]
    if encrypted:
        globals_.append(_record(0x002F, b"\x01\x00" + b"\x00" * 52))
    globals_.append(_record(0x0042, struct.pack("<H", 1200)))
    font = struct.pack("<HHHHHBBBB", 200, 0, 0x7FFF, 400, 0, 0, 0, 0, 0) + _text(
        "Arial", long=False
    )
    globals_ += [_record(0x0031, font)] * 5
    for code, ident in format_ids.items():
        globals_.append(_record(0x041E, struct.pack("<H", ident) + _text(code)))

    def xf(number_format: int, *, style: bool) -> bytes:
        kind = 0xFFF5 if style else 0x0001
        return _record(
            0x00E0,
            struct.pack(
                "<HHHBBBBIIH", 0, number_format, kind, 0x20, 0, 0, 0, 0, 0, 0x20C0
            ),
        )

    globals_ += [xf(0, style=True) for _ in range(15)] + [xf(0, style=False)]
    globals_ += [xf(format_ids[code], style=False) for code in formats]
    globals_.append(_record(0x0293, struct.pack("<HBB", 0x8000, 0, 0xFF)))

    bodies = []
    for item in sheets:
        if item.kind == 2:
            bodies.append(bof(0x0020) + _record(0x000A))
            continue
        records = [bof(0x0040 if item.kind == 1 else 0x0010)]
        used = list(item.cells) + list(item.blanks)
        last_row = max((r for r, _ in used), default=-1) + 1
        last_column = max((c for _, c in used), default=-1) + 1
        records.append(
            _record(0x0200, struct.pack("<IIHHH", 0, last_row, 0, last_column, 0))
        )
        for column in item.hidden_columns:
            records.append(
                _record(0x007D, struct.pack("<HHHHHH", column, column, 2340, 15, 1, 0))
            )
        for r in item.hidden_rows:
            records.append(
                _record(
                    0x0208, struct.pack("<HHHHHHHH", r, 0, 256, 255, 0, 0, 0x0120, 15)
                )
            )
        for (r, c), value in sorted(item.cells.items()):
            style = xf_of.get(item.formats.get((r, c), ""), 15)
            if isinstance(value, str):
                records.append(
                    _record(0x0204, struct.pack("<HHH", r, c, style) + _text(value))
                )
            elif isinstance(value, tuple):
                result = struct.pack("<d", value[1])
                formula = struct.pack("<HHH", r, c, style) + result
                # A formula =1+1, its stored result kept.
                formula += (
                    struct.pack("<HIH", 0, 0, 7) + b"\x1e\x01\x00\x1e\x01\x00\x03"
                )
                records.append(_record(0x0006, formula))
            else:
                records.append(
                    _record(0x0203, struct.pack("<HHHd", r, c, style, float(value)))
                )
        for r, c in item.blanks:
            records.append(_record(0x0201, struct.pack("<HHH", r, c, 15)))
        if item.merged:
            ranges = b"".join(struct.pack("<HHHH", *ref) for ref in item.merged)
            records.append(
                _record(0x00E5, struct.pack("<H", len(item.merged)) + ranges)
            )
        records.append(_record(0x000A))
        bodies.append(b"".join(records))

    def boundsheets(offsets: list[int]) -> list[bytes]:
        return [
            _record(
                0x0085,
                struct.pack("<IBB", offset, item.visibility, item.kind)
                + _text(item.name, long=False),
            )
            for offset, item in zip(offsets, sheets, strict=True)
        ]

    head = b"".join(globals_)
    tail = _record(0x000A)
    size = len(head) + sum(map(len, boundsheets([0] * len(sheets)))) + len(tail)
    # Padding records PRISM never reads, so that the stream is a standard one.
    padding = b""
    while size + len(padding) < STANDARD_STREAM:
        padding += _record(0x01C1, b"\x00" * 1000)
    start = size + len(padding)
    offsets = []
    for body in bodies:
        offsets.append(start)
        start += len(body)
    return head + padding + b"".join(boundsheets(offsets)) + tail + b"".join(bodies)


def _entry(name: str, kind: int, *, child=NONE, right=NONE, start=END, size=0) -> bytes:
    encoded = (name + "\x00").encode("utf-16-le")
    return (
        encoded.ljust(64, b"\x00")
        + struct.pack("<HBB", len(encoded), kind, 1)
        + struct.pack("<III", NONE, right, child)
        + b"\x00" * 16
        + struct.pack("<I", 0)
        + b"\x00" * 16
        + struct.pack("<IQ", start, size)
    )


def compound_file(
    streams: list[tuple[str, bytes]], *, storage: str | None = None
) -> bytes:
    """An OLE compound file with these streams under its root, the last one
    inside a storage named `storage` when given. Each stream is at least
    STANDARD_STREAM long."""
    sectors: list[bytes] = []
    fat: list[int] = []
    starts = []
    for _, data in streams:
        assert len(data) >= STANDARD_STREAM
        padded = data.ljust(-(-len(data) // SECTOR) * SECTOR, b"\x00")
        first = len(sectors)
        count = len(padded) // SECTOR
        for index in range(count):
            sectors.append(padded[index * SECTOR : (index + 1) * SECTOR])
            fat.append(first + index + 1 if index + 1 < count else END)
        starts.append(first)
    entries = [b""]
    ids = list(range(1, len(streams) + 1))
    names = [name for name, _ in streams]
    if storage is None:
        for index, (name, data) in enumerate(streams):
            right = ids[index + 1] if index + 1 < len(streams) else NONE
            entries.append(
                _entry(name, 2, right=right, start=starts[index], size=len(data))
            )
        root_child = 1
    else:
        # Root -> first streams (siblings) -> storage -> its one stream.
        *outer, inner = list(zip(names, streams, starts, strict=True))
        storage_id = len(outer) + 1
        for index, (name, (_, data), start) in enumerate(outer):
            right = index + 2
            entries.append(_entry(name, 2, right=right, start=start, size=len(data)))
        entries.append(_entry(storage, 1, child=storage_id + 1))
        entries.append(_entry(inner[0], 2, start=inner[2], size=len(inner[1][1])))
        root_child = 1
    entries[0] = _entry("Root Entry", 5, child=root_child)
    directory = b"".join(entries)
    directory = directory.ljust(-(-len(directory) // SECTOR) * SECTOR, b"\x00")
    first_directory = len(sectors)
    count = len(directory) // SECTOR
    for index in range(count):
        sectors.append(directory[index * SECTOR : (index + 1) * SECTOR])
        fat.append(first_directory + index + 1 if index + 1 < count else END)
    # FAT sectors hold 128 entries each, themselves included.
    fat_count = 1
    while len(fat) + fat_count > fat_count * 128:
        fat_count += 1
    first_fat = len(sectors)
    fat += [FAT_SECTOR] * fat_count
    fat += [FREE] * (fat_count * 128 - len(fat))
    table = struct.pack(f"<{len(fat)}I", *fat)
    sectors += [table[i * SECTOR : (i + 1) * SECTOR] for i in range(fat_count)]
    difat = [first_fat + i for i in range(fat_count)] + [FREE] * (109 - fat_count)
    header = (
        b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
        + b"\x00" * 16
        + struct.pack("<HHHHH", 0x003E, 0x0003, 0xFFFE, 9, 6)
        + b"\x00" * 6
        + struct.pack(
            "<IIIIIIIII", 0, fat_count, first_directory, 0, 4096, END, 0, END, 0
        )
        + struct.pack("<109I", *difat)
    )
    return header + b"".join(sectors)


def make_xls(
    *sheets: XlsSheet, encrypted: bool = False, vba_project: bool = False
) -> bytes:
    streams = [("Workbook", _workbook_stream(list(sheets), encrypted=encrypted))]
    if vba_project:
        # A VBA project, as Excel keeps it: never read by PRISM.
        streams.append(("dir", b'Sub Auto_Open(): Shell "calc": End Sub' * 120))
        return compound_file(streams, storage="_VBA_PROJECT_CUR")
    return compound_file(streams)
