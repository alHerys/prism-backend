"""Bantuan Estimasi as a pure rule, without the database. The cases follow the
frontend's domain tests: matching by Satuan and every word, the middle value of
Material and of Jasa (an empty price counts as 0), and totals from Kuantitas.
Every value here is invented."""

from decimal import Decimal

import pytest

from app.modules.bank_data_oe.domain.estimate import (
    EstimateError,
    Reference,
    estimate,
    matching,
    plain,
    spellings,
    standard_unit,
    unit_total,
)


def ref(description, unit, material=None, services=None, key="r"):
    return Reference(
        key=key,
        description=description,
        unit=unit,
        material=None if material is None else Decimal(material),
        services=None if services is None else Decimal(services),
    )


TANK = ref("Pengecatan tangki timbun", "m²", "40000", "50000", "a")
WALL = ref("Pengecatan dinding kantor", "m²", "30000", "20000", "b")
TANK_M = ref("Pengecatan tangki timbun", "m", "1", "1", "c")


# --- Satuan Standar and whole numbers (DEC-030, provisional) ----------------
# The same cases as the frontend's estimate-aid tests: a case that differs
# between the two makes both wrong until it is added to both.

SATUAN_STANDAR = [
    ("m²", ["m2", "M2", "m²"]),
    ("m³", ["m3", "M3", "m³"]),
    ("kg", ["kg", "Kg", "KG"]),
    ("l", ["ltr", "liter", "l", "L"]),
    ("ls", ["ls", "Ls", "LS"]),
]


@pytest.mark.parametrize(("standard", "written"), SATUAN_STANDAR)
def test_every_spelling_in_the_list_has_its_satuan_standar(standard, written):
    for spelling in written:
        assert standard_unit(spelling) == standard
        assert standard_unit(f"  {spelling} ") == standard
        assert sorted(spellings(spelling)) == sorted(written)


def test_a_spelling_outside_the_list_is_its_own_satuan_standar():
    assert standard_unit(" Set ") == "Set"
    assert spellings("Set") == ("Set",)
    for unit in ["bh", "buah", "Ea", "pcs", "unit", "m", "m'"]:
        assert standard_unit(unit) == unit
        assert spellings(unit) == (unit,)


@pytest.mark.parametrize(("standard", "written"), SATUAN_STANDAR)
def test_a_reference_matches_whatever_spelling_of_the_satuan_standar(standard, written):
    refs = [ref("Pengecatan tangki", s, key=s) for s in written]
    for asked in [standard, *written]:
        assert [r.key for r in matching(refs, "pengecatan", asked)] == written


def test_units_that_are_not_one_satuan_standar_stay_apart():
    # Spellings outside the list match exactly, case included.
    separate = ["bh", "buah", "Ea", "pcs", "unit", "m", "m'", "Set", "set"]
    refs = [ref("Pipa", u, key=u) for u in separate]
    for unit in separate:
        assert [r.key for r in matching(refs, "pipa", unit)] == [unit]
    # Spaces at the ends are left out, as for a spelling in the list.
    assert [r.key for r in matching(refs, "pipa", " Set ")] == ["Set"]


def test_a_reference_matches_on_the_same_unit_and_every_typed_word():
    found = matching([TANK, WALL, TANK_M], "pengecatan tangki", "m²")
    assert [r.key for r in found] == ["a"]
    assert [r.key for r in matching([TANK, WALL], "pengecatan", "m²")] == ["a", "b"]
    # The Satuan must be exactly the same.
    assert matching([TANK], "tangki", "M²") == []
    # No word typed: nothing matches.
    assert matching([TANK], "   ", "m²") == []


def test_words_match_without_regard_to_case_and_inside_longer_words():
    assert matching([TANK], "TANGKI Timbun", "m²") == [TANK]
    assert matching([TANK], "cat", "m²") == [TANK]
    assert matching([TANK], "tangki baru", "m²") == []


@pytest.mark.parametrize(
    ("typed", "description", "found"),
    [
        ("4", "Pipa 14 inch", False),
        ("4", "Pipa 40 inch", False),
        ("4", "Pipa 4,5 inch", False),
        ("4", "Tangki 4.000 KL", False),
        ("4", 'Pipa 4" Sch 40', True),
        ("4", "Pipa 4 inch", True),
        ("4", "Tangki 14 KL", False),
        ("4", "Tangki 4 KL", True),
        ("pipa 4", "Pipa 14 inch", False),
        ("pipa 4", "Pipa 40 inch", False),
        ("pipa 4", "Pipa 4,5 inch", False),
        ("pipa 4", "Tangki 4.000 KL", False),
        ("pipa 4", 'Pipa 4" Sch 40', True),
        ("pipa 4", "Pipa 4 inch", True),
        ("PIPA 4", "pipa 4 inch", True),
        ("1,5", "Kabel 2x1,5mm", True),
        ("1,5", "Kabel 2x11,5mm", False),
        ("1,5", "Kabel 2x1,55mm", False),
        ("5", "Pipa 4,5 inch", False),
        ("dn50", "Flange DN500", False),
        ("dn50", "Flange DN50", True),
        ("dn50", "Flange DN50 PN16", True),
        ("cat", "Pengecatan tangki", True),
    ],
)
def test_a_number_at_either_end_of_a_typed_word_matches_whole(
    typed, description, found
):
    assert bool(matching([ref(description, "m")], typed, "m")) is found


def test_one_reference_gives_its_own_prices_and_totals_from_the_quantity():
    result = estimate([TANK], "pengecatan tangki", "m²", "10")
    assert result.material_unit_price == Decimal("40000")
    assert result.services_unit_price == Decimal("50000")
    assert result.unit_price == Decimal("90000")
    assert result.material_total == Decimal("400000")
    assert result.services_total == Decimal("500000")
    assert result.total == Decimal("900000")
    assert [r.key for r in result.references] == ["a"]


def test_an_even_count_averages_the_two_middle_values():
    refs = [
        ref("Galian tanah", "m³", "100", "10", "1"),
        ref("Galian tanah", "m³", "300", "40", "2"),
        ref("Galian tanah", "m³", "200", "20", "3"),
        ref("Galian tanah", "m³", "500", "30", "4"),
    ]
    result = estimate(refs, "galian", "m³", "2.5")
    assert result.material_unit_price == Decimal("250")
    assert result.services_unit_price == Decimal("25")
    assert result.unit_price == Decimal("275")
    assert result.total == Decimal("687.5")


def test_an_odd_count_takes_the_middle_value():
    refs = [
        ref("Mobilisasi", "Ls", "5000000", None, "1"),
        ref("Mobilisasi", "Ls", "1000000", None, "2"),
        ref("Mobilisasi", "Ls", "3000000", None, "3"),
    ]
    result = estimate(refs, "mobilisasi", "Ls", "1")
    assert result.material_unit_price == Decimal("3000000")


def test_an_empty_material_or_jasa_counts_as_zero():
    refs = [
        ref("Pembersihan saluran", "m", None, "35000", "1"),
        ref("Pembersihan saluran", "m", "10000", None, "2"),
    ]
    result = estimate(refs, "pembersihan", "m", "4")
    assert result.material_unit_price == Decimal("5000")
    assert result.services_unit_price == Decimal("17500")
    assert result.total == Decimal("90000")


def test_without_a_matching_reference_there_is_no_price():
    result = estimate([TANK], "pondasi", "m²", "10")
    assert result.references == ()
    assert result.unit_price is None
    assert result.total is None


def test_large_and_fractional_figures_stay_exact():
    refs = [
        ref("Pipa", "m", "9007199254740993.125", None, "1"),
        ref("Pipa", "m", "9007199254740993.375", None, "2"),
    ]
    result = estimate(refs, "pipa", "m", "0.1")
    assert result.material_unit_price == Decimal("9007199254740993.25")
    assert result.total == Decimal("900719925474099.325")


@pytest.mark.parametrize("quantity", ["", "-1", "1,2", "NaN", "Infinity", "1e3"])
def test_a_quantity_that_is_not_a_plain_decimal_is_refused(quantity):
    with pytest.raises(EstimateError) as error:
        estimate([TANK], "tangki", "m²", quantity)
    assert error.value.code == "INVALID_QUANTITY"


def test_a_reference_total_keeps_fifty_significant_digits():
    total = unit_total(Decimal("9007199254740993.125000000000001"), Decimal("1"))
    assert plain(total) == "9007199254740994.125000000000001"
    assert plain(unit_total(None, Decimal("35000.50"))) == "35000.5"
