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
