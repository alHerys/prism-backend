"""Generic demo exercises real parser and HTTP composition, without fixtures."""

from scripts.backend_demo import run_demo


def test_synthetic_demo_real_parsers_and_reviewed_results(database):
    report = run_demo()
    assert "actual local parsers" in report["method"]
    assert report["hea"]["hea_displays"] == ["2101", "3100"]
    assert report["hea"]["saved_result_immutable"]
    assert len(set(report["hea"]["source_hashes"])) == 2
    pd = report["price_deviation"]
    assert pd["boundary_110_not_timpang"]
    assert pd["above_110_timpang"]
    assert pd["valid_zero_bid_distinct_from_missing"]
    assert pd["zero_oe_blocked"]
    assert len(pd["vendors"]) == 2
    assert "SIMULATED" in report["hea"]["simulation"]
