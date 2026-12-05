"""What "Ambil N berkas" takes from a checked folder: the same files the
preview shows as taken (frontend `folderPreview`), so the server never takes a
file the Evaluator did not see taken."""

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Taken:
    file: dict[str, Any]
    # The Vendor card the file sits on, as the preview names it; None for the OE.
    vendor: str | None


def vendor_key(name: str) -> str:
    """Exact identity, as the frontend's `vendorNameKey`."""
    return name.strip().lower()


def taken_files(files: list[dict[str, Any]], oe_file_id: str | None) -> list[Taken]:
    oe_options: list[dict[str, Any]] = []
    cards: dict[str, dict[str, Any]] = {}
    for entry in files:
        # A file that could not be read is never taken: Periksa lagi reads it again.
        if entry.get("not_read") or entry["problem"] is not None:
            continue
        if entry["role"] == "OTHER":
            continue
        if entry["role"] == "OE":
            oe_options.append(entry)
            continue
        name = (entry.get("vendor_name") or "").strip()
        if not name:
            # Shown under "Vendor belum diketahui", never taken.
            continue
        card = cards.setdefault(
            vendor_key(name), {"name": name, "FORM_A5": None, "VENDOR_BID": None}
        )
        # A card holds one file per document; a second one is a twin.
        if card[entry["role"]] is None:
            card[entry["role"]] = entry
    oe = next((f for f in oe_options if f["id"] == oe_file_id), None) or (
        oe_options[0] if oe_options else None
    )
    taken: list[Taken] = []
    if oe is not None:
        taken.append(Taken(oe, None))
    for card in cards.values():
        for role in ("FORM_A5", "VENDOR_BID"):
            if card[role] is not None:
                taken.append(Taken(card[role], card["name"]))
    return [entry for entry in taken if not entry.file["already_present"]]
