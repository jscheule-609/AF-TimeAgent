"""Filing thresholds from regional sales (docs/FILING_THRESHOLDS.md)."""
from datetime import date
from types import SimpleNamespace

import pytest

from config.constants import FILING_THRESHOLD_RATES
from pipeline import step5_regulatory_map
from pipeline.step5_regulatory_map import (
    _apply_calibrated_activation, _apply_threshold_checks, map_jurisdictions,
)
from scoring.filing_thresholds import AnnualReport, check_thresholds, regional_sales

ANNOUNCED = date(2025, 6, 1)
B = 1e9


def report(total, currency="USD", year=2024, **regions):
    return AnnualReport(year, currency, total * B, tuple((k, v * B) for k, v in regions.items()))


def verdicts(acquirer, target, announced=ANNOUNCED):
    return {c.jurisdiction: c.verdict for c in check_thresholds(acquirer, target, announced)}


BIG = report(20, US=10, EUROPE=6, CN=4)


def test_large_overlapping_sales_meet_ec_and_samr():
    assert verdicts(BIG, report(5, US=2, EUROPE=2, CN=1)) == {
        "EC": "met", "SAMR": "met", "CMA": "likely"}


def test_domestic_target_is_ruled_out():
    out = verdicts(BIG, report(5, US=5))
    assert out["EC"] == out["SAMR"] == "not_met"


def test_no_regional_table_is_unknown_not_domestic():
    out = verdicts(BIG, report(5))
    assert out == {"EC": "unknown", "SAMR": "unknown", "CMA": "unknown"}


def test_total_revenue_is_a_ceiling_without_a_table():
    out = verdicts(BIG, report(0.05))
    assert out["EC"] == out["SAMR"] == "not_met"


def test_missing_report_or_unknown_currency_gives_no_checks():
    assert check_thresholds(BIG, None, ANNOUNCED) == []
    assert check_thresholds(BIG, report(5, currency="XAF", US=5), ANNOUNCED) == []


def test_non_us_total_beside_a_few_countries_leaves_room_for_europe():
    # Cummins 2021: US, China, India and "Non-US" add up to the total
    acquirer = report(24, US=12.5, CN=3.2, OTHER_COUNTRY=1.1, FOREIGN=7.2)
    assert regional_sales(acquirer, ANNOUNCED).eu.high == pytest.approx(7.2 * B)
    # here "Non-US" is all sales abroad and already contains China and Europe
    inside = report(24, US=12, CN=4, EUROPE=8, FOREIGN=12)
    assert regional_sales(inside, ANNOUNCED).eu.high == pytest.approx(8 * B)


def test_samr_threshold_follows_the_announcement_date():
    # $90M is about RMB 640M: above the old 400M, below the 800M of 2024
    target = report(5, US=4.91, CN=0.09)
    assert verdicts(BIG, target, date(2024, 1, 25))["SAMR"] == "met"
    assert verdicts(BIG, target, date(2024, 1, 26))["SAMR"] == "not_met"


def test_asia_row_counts_towards_china_as_a_range():
    target = report(5, US=4, APAC=1)
    assert verdicts(BIG, target)["SAMR"] == "likely"
    sales = regional_sales(target, ANNOUNCED)
    assert (sales.china.low, sales.china.high) == (0, 1 * B)


def test_dollars_are_converted_to_euro():
    # $260M is EUR 240M: short of 250M each; the parties total under EUR 2.5bn
    # times two, so only the second route could apply, and it does
    small = report(2.0, US=1.74, EU_COUNTRY=0.26)
    acquirer = report(1.0, US=0.7, EU_COUNTRY=0.3)
    assert verdicts(acquirer, small)["EC"] == "met"
    assert verdicts(report(0.5, US=0.2, EU_COUNTRY=0.3), small)["EC"] == "not_met"


def test_foreign_reporting_currency_is_converted():
    sales = regional_sales(report(7.189, currency="CNY", CN=7.189), ANNOUNCED)
    assert sales.total == pytest.approx(1 * B)
    assert sales.china.mid == pytest.approx(1 * B)


def test_uk_sales_stop_counting_as_eu_after_brexit():
    r = report(5, US=4, GB=1)
    assert regional_sales(r, date(2020, 12, 31)).eu.low == 1 * B
    assert regional_sales(r, date(2021, 1, 1)).eu.low == 0


def test_cma_looks_at_the_target_only():
    uk = report(5, US=4, GB=1)
    home = report(5, US=5)
    assert verdicts(home, uk)["CMA"] == "met"
    assert verdicts(uk, home)["CMA"] == "not_met"


def test_named_countries_without_home_are_a_regional_table():
    sales = regional_sales(report(5, OTHER_COUNTRY=4, OTHER=1), ANNOUNCED)
    assert sales.has_regions and sales.eu.high == pytest.approx(1e9)


def test_other_only_rows_are_not_a_regional_table():
    assert not regional_sales(report(5, OTHER=1), ANNOUNCED).has_regions


# -- step 5 -----------------------------------------------------------------

def test_verdicts_become_probabilities_and_existing_evidence_stands():
    existing = object()
    requirements = {"EC": existing}
    ruled_out = _apply_threshold_checks(
        check_thresholds(BIG, report(5, US=2, EUROPE=2, CN=1), ANNOUNCED), requirements)
    assert ruled_out == frozenset()
    assert requirements["EC"] is existing
    samr = requirements["SAMR"]
    assert not samr.is_required and samr.applicability == FILING_THRESHOLD_RATES["SAMR", "met"]
    assert samr.revenue_data["verdict"] == "met"


def test_cma_is_never_ruled_out():
    ruled_out = _apply_threshold_checks(
        check_thresholds(BIG, report(5, US=5), ANNOUNCED), {})
    assert ruled_out == {"EC", "SAMR"}


def test_ruled_out_jurisdiction_gets_no_base_rate(monkeypatch):
    monkeypatch.setattr("config.calibration.get_rate", lambda key: 0.1)
    requirements = {}
    _apply_calibrated_activation(requirements, frozenset({"SAMR"}))
    assert set(requirements) == {"CFIUS"}


@pytest.mark.asyncio
@pytest.mark.parametrize("target, has_ec", [(report(5, US=5), False), (report(5), True)])
async def test_comparables_cannot_add_a_ruled_out_review(monkeypatch, target, has_ec):
    async def reports(deal_pk):
        return {"acquirer": BIG, "target": target}

    async def nothing(*args, **kwargs):
        return {}

    monkeypatch.setattr("db.queries_annual_reports.load_annual_reports", reports)
    monkeypatch.setattr("db.read_autoresearch.load_regulatory_flags_from_mars", nothing)
    monkeypatch.setattr(step5_regulatory_map, "_check_deal_conditions", nothing)
    monkeypatch.setattr(step5_regulatory_map, "_infer_conditions_from_comps", nothing)
    monkeypatch.setattr("config.calibration.get_rate", lambda key: None)
    comps = [SimpleNamespace(deals=[SimpleNamespace(deal_pk=i, jurisdictions_required=["EC"])
                                    for i in range(3)])]
    mapped = await map_jurisdictions(
        None, None, None, comps, mars_deal_pk=1,
        deal_params=SimpleNamespace(announcement_date=ANNOUNCED, gics_sector=None))
    assert ("EC" in {r.jurisdiction for r in mapped}) == has_ec
