"""Pengadaan rules shared with the frontend (DEC-024)."""

from typing import Literal

# The Fungsi User of Pertamina Regional Kalimantan; Pertamina confirmed the
# list as fixed (DEC-024). Same order and spelling as the frontend.
FUNGSI: tuple[str, ...] = (
    "Region Manager Corporate Sales Kalimantan",
    "Retail Sales Kalimantan",
    "Supply & Distribution Kalimantan",
    "Aviation Kalimantan",
    "Sepinggan Group",
    "Distribution Reliability & Engineering Kalimantan",
    "HSSE Kalimantan",
    "Comm. & CSR Kalimantan",
    "Asset Operation Kalimantan",
    "Operational Risk Kalimantan",
    "Legal Counsel Kalimantan",
    "Human Capital Kalimantan",
    "Medical Kalimantan",
    "Finance Region Kalimantan",
    "IT Kalimantan",
)

# Kategori Pengadaan: Barang, Jasa, or both (two checkboxes in the page).
ProcurementCategory = Literal["Barang", "Jasa", "Barang/Jasa"]
PROCUREMENT_CATEGORIES: tuple[str, ...] = ("Barang", "Jasa", "Barang/Jasa")


def _key(text: str) -> str:
    return " ".join(text.split()).lower()


def match_fungsi(text: str | None) -> str | None:
    """The Fungsi named exactly by `text`, ignoring case and spacing."""
    if not text:
        return None
    wanted = _key(text)
    return next((name for name in FUNGSI if _key(name) == wanted), None)


def vendor_name_key(name: str) -> str:
    """Vendor names match exactly, ignoring case and surrounding spaces."""
    return name.strip().lower()
