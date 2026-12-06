"""Acuan Mirip (DEC-031, provisional) as a pure rule, without AI: which
Referensi Historis found by meaning join those found by words. Scores are
written by hand. The cases follow the frontend's domain tests: a case that
differs between the two makes both wrong until it is added to both. Every
value here is invented."""

from decimal import Decimal

import pytest

from app.modules.bank_data_oe.domain.estimate import Reference
from app.modules.bank_data_oe.domain.similar import similar, size_numbers


def ref(description, key, unit="bh"):
    return Reference(
        key=key,
        description=description,
        unit=unit,
        material=Decimal(1),
        services=None,
    )


# --- size numbers -----------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "sizes"),
    [
        ("katup gerbang 6 inci", {"6"}),
        ("Gate valve 150# diameter 6 inci", {"6"}),
        ("Gate valve ANSI 150 flanged dia. 6 inci", {"6"}),
        ('Gate valve 6"', {"6"}),
        ("Flange Ø6", {"6"}),
        ("Flange DN50 PN16", {"50"}),
        ("pipa 4 inch", {"4"}),
        ("Pipa baja 4 INCH", {"4"}),
        ("Gate valve diameter 8 inci", {"8"}),
        ("Gate valve dia. 14 inci", {"14"}),
        ("Kabel NYY 4x50 mm2", {"50"}),
        ("Kabel NYY 4x50 mm²", {"50"}),
        ("Kabel 2x1,5mm", {"1.5"}),
        ("Pelat tebal 1.5 mm", {"1.5"}),
        ("Pipa 1/2 inci", {"1/2"}),
        ("Urugan pasir tebal 10 cm", {"10"}),
        # Not size numbers: mutu beton, campuran, a weight, a power.
        ("Beton mutu K-275", set()),
        ("Plesteran 1 PC : 3 Psr", set()),
        ("Alat pemadam api ringan powder 6 kg", set()),
        ("Lampu LED kedap ledakan 40 W", set()),
        ("genset", set()),
    ],
)
def test_a_size_number_has_a_size_unit_after_it_or_a_diameter_mark_before_it(
    text, sizes
):
    assert size_numbers(text) == sizes


# --- choosing Acuan Mirip ---------------------------------------------------

MIN_SCORE = 0.75
WORDS_1 = [ref("Katup gerbang 6 inci", "w1")]
WORDS_2 = [*WORDS_1, ref("Katup gerbang 6 inci flens", "w2")]
WORDS_3 = [*WORDS_2, ref("Katup gerbang 6 inci las", "w3")]


def keys(found):
    return [r.key for r in found]


def test_three_references_found_by_words_take_no_acuan_mirip():
    candidates = [(ref("Gate valve 6 inci", "a"), 0.9)]
    assert similar("katup gerbang 6 inci", WORDS_3, candidates, MIN_SCORE) == []


def test_a_score_at_the_limit_is_taken_and_one_below_is_not():
    at_limit = [(ref("Gate valve 6 inci", "a"), 0.75)]
    below = [(ref("Gate valve 6 inci", "a"), 0.749)]
    assert keys(similar("katup gerbang 6 inci", [], at_limit, MIN_SCORE)) == ["a"]
    assert similar("katup gerbang 6 inci", [], below, MIN_SCORE) == []


def test_every_size_number_searched_must_be_in_the_uraian():
    candidates = [
        (ref("Gate valve diameter 8 inci", "eight"), 0.81),
        (ref("Gate valve dia. 14 inci", "fourteen"), 0.80),
        (ref("Gate valve 150# diameter 6 inci", "diameter"), 0.79),
        (ref("Gate valve ANSI 150 flanged dia. 6 inci", "dia"), 0.78),
        (ref('Gate valve 6"', "quote"), 0.77),
        (ref("Flange Ø6", "slashed"), 0.76),
    ]
    found = similar("katup gerbang 6 inci", [], candidates, MIN_SCORE)
    assert keys(found) == ["diameter", "dia", "quote"]


def test_numbers_that_are_not_sizes_need_not_match():
    candidates = [
        (ref("Beton mutu K-250 campuran 1 PC : 2", "beton", "m³"), 0.8),
        (ref("Kabel NYY 4x35 mm²", "kabel 35", "m"), 0.9),
    ]
    beton = similar("beton K-275 campuran 1 PC : 3", [], candidates[:1], MIN_SCORE)
    assert keys(beton) == ["beton"]
    # "50 mm2" searches the size 50.
    assert similar("kabel 50 mm2", [], candidates[1:], MIN_SCORE) == []
    nyy_50 = [(ref("Kabel NYY 4x50 mm²", "kabel 50", "m"), 0.8)]
    assert keys(similar("kabel 50 mm2", [], nyy_50, MIN_SCORE)) == ["kabel 50"]


def test_acuan_mirip_are_added_until_there_are_three_references():
    two_and_two = [
        (ref("Gate valve 150# diameter 6 inci", "a1"), 0.807),
        (ref("Gate valve 150# diameter 6 inci", "a2"), 0.807),
        (ref("Gate valve ANSI 150 flanged dia. 6 inci", "b1"), 0.8033),
        (ref("Gate valve ANSI 150 flanged dia. 6 inci", "b2"), 0.8033),
        (ref("Tee diameter 6 inci", "tee"), 0.7673),
    ]
    # No word found: two uraian of two references each, four in all.
    found = similar("katup gerbang 6 inci", [], two_and_two, MIN_SCORE)
    assert keys(found) == ["a1", "a2", "b1", "b2"]

    one_each = [
        (ref("Gate valve 6 inci", "a"), 0.8),
        (ref("Gate valve dia. 6 inci", "b"), 0.79),
    ]
    # Two found by words and one uraian of one reference: three, then stop.
    assert keys(similar("katup gerbang 6 inci", WORDS_2, one_each, MIN_SCORE)) == ["a"]
    # One found by words: two more.
    found = similar("katup gerbang 6 inci", WORDS_1, one_each, MIN_SCORE)
    assert keys(found) == ["a", "b"]


def test_every_reference_of_one_uraian_is_taken_together_ignoring_case():
    candidates = [
        (ref("Gate valve 6 inci", "a"), 0.8),
        (ref("Gate valve dia. 6 inci", "b"), 0.79),
        (ref("GATE VALVE 6 INCI", "A"), 0.78),
        (ref("Gate valve 6 inci flanged", "c"), 0.77),
    ]
    found = similar("katup gerbang 6 inci", WORDS_1, candidates, MIN_SCORE)
    assert keys(found) == ["a", "A"]


def test_a_reference_below_the_limit_stays_out_even_with_its_uraian_taken():
    candidates = [
        (ref("Gate valve 6 inci", "a"), 0.8),
        (ref("Gate Valve 6 Inci", "a below"), 0.6),
        (ref("Gate valve dia. 6 inci", "b"), 0.79),
    ]
    found = similar("katup gerbang 6 inci", [], candidates, MIN_SCORE)
    assert keys(found) == ["a", "b"]


def test_nothing_close_enough_takes_nothing():
    candidates = [
        (ref("Overhaul pompa", "pompa", "unit"), 0.61),
        (ref("Kalibrasi meter arus", "meter", "unit"), 0.61),
    ]
    assert similar("genset", [], candidates, MIN_SCORE) == []
