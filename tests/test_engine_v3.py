"""The reworked engine: guidance is the base, the approvals schedule
holds it to what can happen, review risk extends it.

No database: the facts are plain dicts (tests/fixtures/engine_v3_deals
holds three Active deals as MARS had them on 2026-12-22).
"""
import asyncio
from datetime import date, timedelta

import numpy as np
import pytest

from models.antitrust import OverlapAssessment
from models.climate import RegulatoryClimate
from models.comparables import ComparableDeal, ComparableGroup, ComparableSource
from models.deal import BuyerType, DealParameters, DealStructure
from pipeline.step2b_guidance_anchor import (
    guidance_width_band, guidance_window_from_row, parse_guidance,
    residuals_for_window,
)
from pipeline.step3_comparables import (
    approval_lags_from_summary, build_comparable_summary,
)
from pipeline.step5_regulatory_map import (
    add_business_days, approval_key, build_requirements, key_from_name,
    parse_filing_deadline,
)
from pipeline.step5_5_state_machine import simulate_regulatory_paths
from pipeline.step6_timeline import assemble_timeline
from pipeline.step8_guidance_reconciliation import reconcile_with_guidance
from scoring.distribution import build_close_distribution
from scoring.filing_thresholds import AnnualReport, check_thresholds
from scoring.schedule import sample_approval, vote_schedule
from tests.fixtures import engine_v3_deals as F

ANN = date(2026, 11, 2)
AS_OF = date(2026, 12, 22)


# ── 1. Guidance ──────────────────────────────────────────

@pytest.mark.parametrize("text,lo,hi", [
    ("Q1 2027", date(2027, 1, 1), date(2027, 3, 31)),
    ("H1 2027", date(2027, 1, 1), date(2027, 6, 30)),
    ("Q4 2026 or Q1 2027", date(2026, 10, 1), date(2027, 3, 31)),
    ("Late 2026 or Early 2027", date(2026, 9, 1), date(2027, 4, 30)),
    ("February 2027", date(2027, 2, 1), date(2027, 2, 28)),
    ("Mid to late March 2027", date(2027, 3, 11), date(2027, 3, 31)),
    ("12/29/2026", date(2026, 12, 29), date(2026, 12, 29)),
    ("By the end of 2026", date(2026, 10, 1), date(2026, 12, 31)),
    ("Late Q1 2027", date(2027, 3, 1), date(2027, 3, 31)),
    ("Spring 2027", date(2027, 3, 1), date(2027, 5, 31)),
    ("In the second half of CRWD's FY2028 (between August 2027 and "
     "January 2028)", date(2027, 8, 1), date(2028, 1, 31)),
    ("fourth quarter of 2026", date(2026, 10, 1), date(2026, 12, 31)),
    ("2Q27", date(2027, 4, 1), date(2027, 6, 30)),
])
def test_guidance_formats_seen_in_mars(text, lo, hi):
    assert parse_guidance(text, ANN) == (lo, hi)


@pytest.mark.parametrize("text", [
    "TBD (No DMA)", "None Provided", "No DMA", "Adams", "", None,
    "The deal may close", "As soon as practicable",
])
def test_guidance_that_says_nothing_is_not_parsed(text):
    assert parse_guidance(text, ANN) == (None, None)


def test_company_guidance_comes_first_then_journal_then_expected_close():
    row = {
        "closing_guidance_companies": "TBD (No DMA)",
        "closing_guidance_arbjournal": "Q2 2027",
        "date_expected_close": "Q1 2027",
    }
    window = guidance_window_from_row(row, ANN)
    assert window.source == "arbjournal"
    assert (window.earliest, window.latest) == (date(2027, 4, 1), date(2027, 6, 30))
    row["closing_guidance_companies"] = "H2 2027"
    assert guidance_window_from_row(row, ANN).source == "company"
    assert guidance_window_from_row(
        {"date_expected_close": "Q1 2027"}, ANN).source == "expected_close"
    assert guidance_window_from_row({}, ANN) is None


def test_residuals_follow_the_width_of_the_window():
    cal = {
        "residual_quantiles": {"p50": 0},
        "residual_by_width": {"quarter": {"residual_quantiles": {"p50": -2}}},
    }
    quarter = guidance_window_from_row(
        {"closing_guidance_companies": "Q1 2027"}, ANN)
    half = guidance_window_from_row(
        {"closing_guidance_companies": "H1 2027"}, ANN)
    assert guidance_width_band(89) == "quarter"
    assert guidance_width_band(0) == "date"
    assert residuals_for_window(quarter, cal) == {"p50": -2}
    assert residuals_for_window(half, cal) == {"p50": 0}     # band not fitted
    assert residuals_for_window(None, cal) == {"p50": 0}


def test_calibration_file_has_the_bands():
    from config.calibration import load_calibration
    guidance = load_calibration()["guidance"]
    for band in ("date", "month", "quarter", "half_or_longer"):
        q = guidance["residual_by_width"][band]["residual_quantiles"]
        assert q["p10"] < q["p50"] < q["p90"]


# ── 3. Approvals map ─────────────────────────────────────

def test_one_key_per_approval_whatever_the_source():
    """TA-06: the same review reached two ways is one approval."""
    assert approval_key("antitrust", "US") == "HSR"
    assert approval_key("antitrust", "MX") == "MX_ANTITRUST"
    assert key_from_name("Mexico Antitrust", "antitrust", "MX") == "MX_ANTITRUST"
    assert key_from_name("COFECE") == "MX_ANTITRUST"
    assert approval_key("foreign_investment", "CFIUS") == "CFIUS"
    assert approval_key("foreign_investment", "CA") == "CA_FDI"
    assert key_from_name("Investment Canada") == "CA_FDI"
    assert approval_key(
        "sectoral", "US-CA", "California Public Utilities Commission",
    ) == "STATE_PUC_CA"
    assert approval_key("sectoral", "US", "FCC") == "US_FCC"
    assert approval_key(
        "banking", "US", "Federal Reserve") == "US_FEDERAL_RESERVE"
    assert key_from_name("Federal Reserve") == "US_FEDERAL_RESERVE"


def _params(**kw):
    base = dict(
        acquirer_ticker="A", acquirer_name="A", acquirer_cik="",
        target_ticker="T", target_name="T", target_cik="",
        acquirer_country="US", target_country="US", deal_value_usd=5e9,
        deal_structure=DealStructure.CASH, buyer_type=BuyerType.STRATEGIC,
        announcement_date=ANN, sector="Health Care", industry="",
        gics_sector="Health Care",
    )
    base.update(kw)
    return DealParameters(**base)


def test_not_applicable_vetoes_every_lower_layer_including_hsr(monkeypatch):
    monkeypatch.setattr("config.calibration.get_rate", lambda key: 0.3)
    facts = {"reviews": [
        F._rv("US", "not_applicable"),
        F._rv("CFIUS", "not_applicable", family="foreign_investment"),
    ]}
    reqs = build_requirements(facts, deal_params=_params())
    keys = {r.jurisdiction for r in reqs}
    assert "HSR" not in keys and "CFIUS" not in keys
    assert "SAMR" in keys            # population rate still fires


def test_hsr_default_only_with_a_us_nexus(monkeypatch):
    monkeypatch.setattr("config.calibration.get_rate", lambda key: None)
    assert [r.jurisdiction for r in build_requirements(
        {}, deal_params=_params())] == ["HSR"]
    assert build_requirements({}, deal_params=_params(
        acquirer_country="GB", target_country="AU")) == []


def test_real_deal_map_is_deduplicated_and_reads_all_jurisdictions():
    reqs = {r.jurisdiction: r for r in build_requirements(
        F.MULTI_JURISDICTION["facts"], deal_params=_params())}
    assert set(reqs) == {
        "HSR", "ACCC", "FR_ANTITRUST", "IT_ANTITRUST", "JP_ANTITRUST",
        "CMA", "AT_ANTITRUST", "DE_ANTITRUST",
    }
    assert reqs["HSR"].status == "filed"
    assert reqs["HSR"].filing_date == date(2026, 12, 11)
    assert reqs["HSR"].review_deadline == date(2027, 1, 11)
    assert reqs["CMA"].status == "not_filed"
    assert reqs["DE_ANTITRUST"].filing_date == date(2026, 12, 15)


def test_placeholders_and_the_sec_are_not_approvals():
    done = {r.jurisdiction: r for r in build_requirements(
        F.APPROVALS_DONE["facts"], deal_params=_params())}
    assert set(done) == {"HSR", "DE_ANTITRUST"}      # no EC/SAMR/CMA/CFIUS
    assert done["HSR"].status == "cleared"
    assert done["HSR"].clearance_date == date(2026, 11, 17)
    long_dated = {r.jurisdiction for r in build_requirements(
        F.LONG_DATED["facts"], deal_params=_params())}
    assert not any("SEC" in k for k in long_dated)


def test_a_filing_outranks_the_journal_on_dates():
    reqs = {r.jurisdiction: r for r in build_requirements(
        F.LONG_DATED["facts"], deal_params=_params())}
    # journal row says 30 Nov, the proxy says 19 Nov
    assert reqs["HSR"].filing_date == date(2026, 11, 19)
    # the journal's one date on every condition is not a filing date
    assert reqs["CA_ANTITRUST"].filing_date is None
    assert reqs["CA_ANTITRUST"].status == "filed"


def test_dma_file_by_clause_becomes_an_expected_filing_date():
    agreement = date(2026, 11, 23)          # a Monday
    assert add_business_days(agreement, 10) == date(2026, 12, 7)
    assert parse_filing_deadline(
        "within ten business days after the date of the Merger Agreement",
        agreement) == date(2026, 12, 7)
    assert parse_filing_deadline(
        "no later than thirty (30) days after signing", agreement,
    ) == agreement + timedelta(days=30)
    assert parse_filing_deadline(
        "as promptly as practicable", agreement) is None

    facts = {
        "deal": {"definitive_agreement_date": agreement},
        "filing_approvals": [F._appr(
            "US", "FTC/DOJ",
            deadline_text="within ten business days after the date of "
                          "the Merger Agreement")],
    }
    hsr = build_requirements(facts, deal_params=_params())[0]
    assert hsr.jurisdiction == "HSR"
    assert hsr.expected_filing_date == date(2026, 12, 7)
    assert hsr.expected_filing_basis == "dma_deadline"


def _report(total_bn, **regions_bn):
    return AnnualReport(
        fiscal_year=2025, currency="USD", total_revenue=total_bn * 1e9,
        regions=tuple((k, v * 1e9) for k, v in regions_bn.items()))


BIG = _report(40, US=20, EUROPE=12, CN=8)


def test_revenue_by_geography_adds_a_review_with_its_tested_rate(monkeypatch):
    monkeypatch.setattr("config.calibration.get_rate", lambda key: None)
    checks = check_thresholds(BIG, _report(5, US=2, EUROPE=2, CN=1), ANN)
    reqs = {r.jurisdiction: r for r in build_requirements(
        {}, deal_params=_params(), threshold_checks=checks)}
    assert reqs["EC"].source == "revenue_threshold"
    assert not reqs["EC"].is_required and reqs["EC"].applicability == 0.8
    assert reqs["EC"].jurisdiction_code == "EU"
    assert reqs["SAMR"].applicability == 0.74
    # a not_applicable review in MARS still outranks the revenue screen
    vetoed = {r.jurisdiction for r in build_requirements(
        {"reviews": [F._rv("EU", "not_applicable")]},
        deal_params=_params(), threshold_checks=checks)}
    assert "EC" not in vetoed and "SAMR" in vetoed
    domestic = check_thresholds(BIG, _report(5, US=5), ANN)
    assert {r.jurisdiction for r in build_requirements(
        {}, deal_params=_params(), threshold_checks=domestic)} == {"HSR"}


def _comp(pk, jurisdictions, days=150, source=ComparableSource.SECTOR_MATCH,
          second_request=False):
    return ComparableDeal(
        deal_pk=pk, deal_id=str(pk), acquirer="A", target=f"T{pk}",
        sector="Health Care", industry="x", deal_structure="cash",
        buyer_type="strategic", announcement_date=date(2024, 1, 10),
        close_date=date(2024, 1, 10) + timedelta(days=days),
        timeline_days=days, deal_outcome="Closed",
        jurisdictions_required=jurisdictions,
        had_second_request=second_request, source=source,
    )


def test_comparable_precedent_suggests_and_revenue_can_overrule(monkeypatch):
    monkeypatch.setattr("config.calibration.get_rate", lambda key: None)
    group = ComparableGroup(
        source=ComparableSource.SECTOR_MATCH,
        deals=[_comp(i, ["HSR", "EC"]) for i in range(1, 5)], count=4,
    )
    summary = build_comparable_summary([group], [])
    assert summary["approvals"]["EC"]["rate"] == 1.0

    reqs = {r.jurisdiction: r for r in build_requirements(
        {}, comparable_groups=[group], comparable_summary=summary,
        deal_params=_params())}
    assert reqs["EC"].source == "comparable_precedent"
    assert not reqs["EC"].is_required          # a suggestion, never a fact
    assert reqs["EC"].applicability == 0.9

    # the target sells nothing in Europe: the threshold cannot be reached
    below = {r.jurisdiction for r in build_requirements(
        {}, comparable_groups=[group], comparable_summary=summary,
        deal_params=_params(),
        threshold_checks=check_thresholds(BIG, _report(5, US=5), ANN))}
    assert "EC" not in below

    # once a filing lists the approvals, precedent adds nothing
    listed = {r.jurisdiction for r in build_requirements(
        {"filing_approvals": [F._appr("US", "FTC/DOJ")]},
        comparable_groups=[group], comparable_summary=summary,
        deal_params=_params())}
    assert listed == {"HSR"}


# ── 2. Comparables ───────────────────────────────────────

def test_comparable_summary_reports_approvals_lags_and_drivers():
    ann = date(2024, 1, 10)
    deals = [_comp(i, [], days=100 + 10 * i) for i in range(1, 7)]
    deals += [_comp(10 + i, [], days=400 + 10 * i,
                    source=ComparableSource.ACQUIRER_HISTORY)
              for i in range(1, 7)]
    groups = [
        ComparableGroup(source=ComparableSource.ACQUIRER_HISTORY,
                        deals=deals[6:], count=6),
        ComparableGroup(source=ComparableSource.SECTOR_MATCH,
                        deals=deals[:6], count=6),
    ]

    def review(pk, code, lag, days, phase2=False, family="antitrust"):
        filed = ann + timedelta(days=lag)
        return {
            "deal_pk": pk, "review_family": family,
            "jurisdiction_code": code, "regulator_name": "", "agency": "",
            "review_status": "cleared", "filing_date": filed,
            "clearance_date": filed + timedelta(days=days),
            "phase_2_start_date": filed + timedelta(days=30) if phase2 else None,
            "date_announced": ann,
        }

    reviews = [review(d.deal_pk, "US", 14, 30) for d in deals[:6]]
    reviews += [review(d.deal_pk, "US", 20, 300, phase2=True) for d in deals[6:]]
    reviews += [review(d.deal_pk, "EU", 60, 120) for d in deals[6:]]
    summary = build_comparable_summary(groups, reviews)

    assert summary["deals"] == 12 and summary["acquirer_prior_deals"] == 6
    hsr, ec = summary["approvals"]["HSR"], summary["approvals"]["EC"]
    assert hsr["n"] == 12 and hsr["extended_rate"] == 0.5
    assert ec["n"] == 6 and ec["acquirer_n"] == 6
    assert ec["filing_lag_days"]["p50"] == 60
    assert ec["review_days"]["p50"] == 120
    text = " ".join(summary["drivers"])
    assert "Extended reviews" in text and "EC" in text
    assert approval_lags_from_summary(summary)["EC"]["p50"] == 60
    assert summary["slowest_deals"][0]["extended"] == ["HSR"]


# ── 5. Schedule and distribution ─────────────────────────

async def _simulate(facts, params=None):
    params = params or _params()
    reqs = build_requirements(facts, deal_params=params)
    return await simulate_regulatory_paths(
        reqs, OverlapAssessment(overlap_type="none", overlap_severity="none"),
        [], params, None, climate=RegulatoryClimate(),
    )


def _sim(facts, params=None):
    return asyncio.run(_simulate(facts, params))


def test_a_clearance_closes_only_its_own_review():
    """TA-05: HSR cleared, another review still open - the open one
    still sets the schedule."""
    facts = {"reviews": [
        F._rv("US", "cleared", fd=date(2026, 11, 10), cd=date(2026, 12, 1)),
        F._rv("CN", "phase_1", fd=date(2026, 12, 1)),
    ]}
    sim = _sim(facts)
    rng = np.random.default_rng(1)
    hsr = sample_approval(sim.jurisdictions[0], 4000, rng, ANN, 50.0)
    samr = sample_approval(sim.jurisdictions[1], 4000, rng, ANN, 50.0)
    assert set(hsr["clear"]) == {29.0}
    assert (samr["clear"] > 50).all() and np.median(samr["clear"]) > 60

    both = build_close_distribution(
        simulation=sim, announcement_date=ANN, elapsed_days=50.0,
        is_tender=True, dma_close_gap=0, seed=1)
    alone = build_close_distribution(
        simulation=sim.model_copy(update={"jurisdictions": sim.jurisdictions[:1]}),
        announcement_date=ANN, elapsed_days=50.0, is_tender=True,
        dma_close_gap=0, seed=1)
    assert both["p50"] > 60
    assert both["p50"] > (alone or {"p50": 0})["p50"]


def test_filing_date_precedence_actual_then_expected_then_lag():
    def approval(**kw):
        sim = _sim({"reviews": [F._rv("US", "not_filed", source="filing", **kw)]})
        return sample_approval(
            sim.jurisdictions[0], 2000, np.random.default_rng(3), ANN, None)

    expected = approval(efd=ANN + timedelta(days=12))
    assert set(expected["filing"]) == {12.0} and expected["dated"]
    assert expected["basis"] == "mars_expected"
    lagged = approval()
    assert not lagged["dated"] and lagged["basis"] == "machine_lag"
    assert len(set(lagged["filing"])) > 100


def test_an_expected_filing_date_that_passed_is_pushed_past_today():
    sim = _sim({"reviews": [F._rv(
        "US", "not_filed", source="filing", efd=ANN + timedelta(days=10))]})
    drawn = sample_approval(
        sim.jurisdictions[0], 2000, np.random.default_rng(3), ANN, 40.0)
    assert (drawn["filing"] > 40).all()
    assert drawn["basis"] == "mars_expected_passed"


def test_clean_schedule_leaves_guidance_alone_and_a_late_one_moves_it():
    resid = {"p10": -45, "p25": -26, "p50": -2, "p75": 19, "p90": 45}
    on_time = _sim({"reviews": [F._rv("US", "phase_1", fd=ANN + timedelta(days=14))]})
    guided = build_close_distribution(
        guidance_days=150, guidance_residuals=resid, seed=5)
    held = build_close_distribution(
        simulation=on_time, announcement_date=ANN, guidance_days=150,
        guidance_residuals=resid, is_tender=True, seed=5)
    assert held["base"] == "guidance"
    assert abs(held["p50"] - guided["p50"]) < 6
    assert held["p90"] >= guided["p90"]          # second-request tail

    late = _sim({"reviews": [
        F._rv("US", "phase_1", fd=ANN + timedelta(days=14)),
        F._rv("CN", "not_filed", source="filing", efd=ANN + timedelta(days=150)),
    ]})
    pushed = build_close_distribution(
        simulation=late, announcement_date=ANN, guidance_days=150,
        guidance_residuals=resid, is_tender=True, seed=5)
    assert pushed["p50"] > guided["p50"] + 20
    assert pushed["floor_binding_share"] > 0.8


def test_review_risk_extends_the_tail_not_the_median():
    resid = {"p10": -45, "p25": -26, "p50": -2, "p75": 19, "p90": 45}
    facts = {"reviews": [F._rv("US", "phase_1", fd=ANN + timedelta(days=14))]}

    async def with_overlap(severity):
        params = _params()
        reqs = build_requirements(facts, deal_params=params)
        return await simulate_regulatory_paths(
            reqs, OverlapAssessment(
                overlap_type="horizontal" if severity != "none" else "none",
                overlap_severity=severity),
            [], params, None, climate=RegulatoryClimate())

    low = asyncio.run(with_overlap("none"))
    high = asyncio.run(with_overlap("high"))
    opts = dict(announcement_date=ANN, guidance_days=150,
                guidance_residuals=resid, is_tender=True, n=20000, seed=5)
    d_low = build_close_distribution(simulation=low, **opts)
    d_high = build_close_distribution(simulation=high, **opts)
    assert d_high["p_extended_any"] > d_low["p_extended_any"]
    assert d_high["p90"] > d_low["p90"]
    assert abs(d_high["p50"] - d_low["p50"]) < 20


def test_no_guidance_falls_back_to_schedule_and_corpus():
    sim = _sim({"reviews": [F._rv("US", "phase_1", fd=ANN + timedelta(days=14))]})
    dist = build_close_distribution(
        simulation=sim, announcement_date=ANN, is_tender=True,
        aft_quantiles={"p10": 60, "p25": 80, "p50": 110, "p75": 150, "p90": 220},
        seed=2)
    assert dist["base"] == "schedule"


def test_guidance_that_has_passed_gives_way_to_the_schedule():
    sim = _sim({"reviews": [F._rv("CN", "phase_1", fd=ANN + timedelta(days=200))]})
    dist = build_close_distribution(
        simulation=sim, announcement_date=ANN, guidance_days=100,
        guidance_residuals={"p10": -20, "p50": 0, "p90": 20},
        elapsed_days=260.0, is_tender=True, seed=2)
    assert dist["base"] == "schedule_after_guidance_passed"
    assert dist["p50"] > 260


def test_outside_date_is_a_probability_not_a_cap():
    dist = build_close_distribution(
        guidance_days=150,
        guidance_residuals={"p10": -45, "p50": 0, "p90": 45},
        outside_days=150, seed=4)
    assert 0.4 < dist["probability_by_outside_date"] < 0.6
    assert dist["p90"] > 150


# ── Vote track ───────────────────────────────────────────

def test_vote_schedule_reads_meeting_then_proxy_and_skips_stray_dates():
    ann = F.APPROVALS_DONE["announcement"]
    scheduled = vote_schedule(F.APPROVALS_DONE["facts"], ann, as_of=AS_OF)
    assert scheduled["status"] == "scheduled"
    assert scheduled["date"] == date(2027, 1, 19)

    multi = F.MULTI_JURISDICTION
    estimated = vote_schedule(multi["facts"], multi["announcement"], as_of=AS_OF)
    # the proxy_filed row from before the deal was announced is ignored
    assert estimated["status"] == "estimated"
    assert estimated["date"] == date(2026, 12, 14) + timedelta(days=75)

    passed = vote_schedule({"votes": [{
        "meeting_date": date(2026, 12, 1), "result": "passed",
        "result_date": date(2026, 12, 1)}]}, ann, as_of=AS_OF)
    assert passed["status"] == "passed"
    assert vote_schedule({}, ann)["day"] is None


# ── End to end on three real deals ───────────────────────

async def _run(deal, as_of=AS_OF):
    ann = deal["announcement"]
    params = _params(
        announcement_date=ann, deal_value_usd=deal["value"],
        sector=deal["sector"], gics_sector=deal["sector"])
    window = guidance_window_from_row(deal["guidance"], ann)
    sim = await _simulate(deal["facts"], params)
    vote = vote_schedule(deal["facts"], ann, as_of=as_of)
    report = await assemble_timeline(
        sim, None, None, params, guidance_window=window,
        dma_close_gap=deal["close_gap"], as_of=as_of, vote=vote,
        outside_date=deal["outside"])
    return await reconcile_with_guidance(
        report, None, params, None, sim, [], None,
        guidance_window=window, as_of=as_of)


def _rows(report):
    return {m.milestone: m for m in report.milestones}


def test_real_deal_many_reviews_guidance_held_to_the_schedule():
    report = asyncio.run(_run(F.MULTI_JURISDICTION))
    assert AS_OF < report.p50_close_date <= report.p75_close_date <= report.p90_close_date
    # guided H1 2027: the estimate sits in the window, later than a bare
    # midpoint would be once eight reviews and the vote are counted
    assert date(2027, 3, 1) <= report.p50_close_date <= date(2027, 6, 30)
    assert report.timing_basis["base"] == "guidance"
    assert report.timing_basis["floor_binding_share"] > 0.2
    assert len(report.jurisdictions_modeled) == 8
    rows = _rows(report)
    assert rows["HSR Filing"].actual_date == date(2026, 12, 11)
    # the stated HSR expiry is the clean-case clearance
    assert rows["HSR Clearance"].base_case_date == date(2027, 1, 11)
    assert rows["HSR Clearance"].extended_probability < 0.3
    assert rows["CMA Filing"].status == "estimated"
    assert rows["CMA Filing"].base_case_date > AS_OF
    assert rows["Shareholder Vote"].status == "estimated"
    recon = report.guidance_reconciliation
    assert recon.flag == "aligned" and recon.guidance_source == "company"
    assert recon.outside_date == date(2027, 8, 23)
    assert 50 < report.probability_close_by_outside_date <= 100


def test_real_deal_guided_far_out_is_flagged_as_schedule_ahead():
    report = asyncio.run(_run(F.LONG_DATED))
    # guidance is the base: the approvals alone would finish a year early
    assert date(2027, 10, 1) <= report.p50_close_date <= date(2028, 6, 30)
    recon = report.guidance_reconciliation
    assert recon.flag == "schedule_ahead"
    assert recon.schedule_p50_date < date(2027, 10, 1)
    assert recon.gap_days > 150 and recon.notes


def test_real_deal_with_conditions_met_closes_off_the_vote():
    report = asyncio.run(_run(F.APPROVALS_DONE))
    assert report.timing_basis["base"] == "conditions_met"
    vote_day = date(2027, 1, 19)
    assert vote_day < report.p50_close_date <= vote_day + timedelta(days=14)
    assert report.p90_close_date < date(2027, 3, 31)
    rows = _rows(report)
    assert rows["HSR Clearance"].status == "passed"
    assert rows["Shareholder Vote"].actual_date is None
    assert report.guidance_reconciliation.flag == "aligned"
    assert report.guidance_reconciliation.binding_approval == "shareholder vote"


def test_reconciliation_flags_guidance_at_risk_and_guidance_passed():
    deal = dict(F.APPROVALS_DONE)
    deal["facts"] = dict(deal["facts"], reviews=[
        F._rv("CN", "not_filed", source="filing", efd=date(2027, 3, 15)),
    ], filing_approvals=[], conditions=[])
    at_risk = asyncio.run(_run(deal))
    recon = at_risk.guidance_reconciliation
    assert recon.flag == "schedule_past_guidance"
    assert recon.binding_approval == "SAMR"
    assert any(f.flag == "Guidance at risk" for f in at_risk.risk_flags)
    assert at_risk.p50_close_date > date(2027, 3, 31)     # guidance moved
    assert recon.outside_date_flag in ("p50_past_outside", "p75_past_outside")

    passed = asyncio.run(_run(deal, as_of=date(2027, 4, 20)))
    assert passed.guidance_reconciliation.flag == "guidance_passed"
    assert passed.p50_close_date > date(2027, 4, 20)
    assert any("overdue" in f.flag for f in passed.risk_flags)


def test_no_guidance_is_reported_as_such():
    deal = dict(F.MULTI_JURISDICTION, guidance={})
    report = asyncio.run(_run(deal))
    assert report.guidance_reconciliation.flag == "no_guidance"
    assert report.timing_basis["base"] == "schedule"
    assert report.p50_close_date > AS_OF


def test_proxy_dates_come_from_sec_filings():
    from db.queries_approvals import filings_as_milestones
    ann = date(2026, 11, 2)
    rows = filings_as_milestones([
        {"document_type": "proxy_preliminary", "filing_date": date(2026, 11, 23)},
        {"document_type": "8k_announcement", "filing_date": date(2026, 11, 2)},
    ])
    assert [r["milestone_type"] for r in rows] == ["proxy_filed"]
    est = vote_schedule({"milestones": rows}, ann, as_of=date(2026, 12, 1))
    assert est["status"] == "estimated"
    assert est["date"] == date(2026, 11, 23) + timedelta(days=75)
    rows += filings_as_milestones([
        {"document_type": "proxy_definitive", "filing_date": date(2026, 12, 8)}])
    est = vote_schedule({"milestones": rows}, ann, as_of=date(2026, 12, 10))
    assert est["date"] == date(2026, 12, 8) + timedelta(days=35)
    # a journal vote milestone is no longer a vote
    assert vote_schedule({"milestones": [{
        "milestone_type": "shareholder_vote",
        "actual_date": date(2026, 12, 1)}]}, ann)["status"] == "unknown"
